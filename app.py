from __future__ import annotations

from html import unescape
import json
import logging
import os
import re
import unicodedata
from collections.abc import Callable, Iterable
from typing import Any, Literal, TypeVar
from urllib.parse import quote_plus

from curl_cffi import requests
from flask import Flask, Response
from flask_caching import Cache
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential


GRAPHQL_QUERY_ID = "27060936386852803"
DEFAULT_POST_TTL_SECONDS = 24 * 60 * 60
DEFAULT_USER_TTL_SECONDS = 7 * 24 * 60 * 60
DEFAULT_STORY_TTL_SECONDS = 24 * 60 * 60
INSTAGRAM_EPOCH_MS = 1_314_220_021_721

EMBED_HEADERS = {
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    "accept-language": "en-US,en;q=0.9",
    "cache-control": "max-age=0",
    "referer": "https://www.instagram.com/",
    "sec-fetch-mode": "navigate",
    "upgrade-insecure-requests": "1",
    "user-agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/100.0.4896.60 Safari/537.36",
    "viewport-width": "1280",
}

GRAPHQL_HEADERS = {
    **EMBED_HEADERS,
    "accept": "application/json, text/javascript, */*; q=0.01",
    "X-IG-App-ID": "936619743392459",
    "X-Requested-With": "XMLHttpRequest",
}

USER_HEADERS = {
    "user-agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 15_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/15.0 Mobile/15E148 Safari/604.1",
    "X-IG-App-ID": "936619743392459",
}
USER_API_HOSTS = ("i.instagram.com", "www.instagram.com")
T = TypeVar("T")
HttpMethod = Literal["GET", "POST", "PUT", "DELETE", "OPTIONS", "HEAD", "TRACE", "PATCH", "QUERY"]

cache = Cache()


class InstagramRateLimitError(RuntimeError):
    def __init__(self, retry_after: str | None = None) -> None:
        super().__init__("Instagram rate limit exceeded")
        self.retry_after = retry_after


class InstagramRetryableError(RuntimeError):
    def __init__(self, response: Any = None) -> None:
        super().__init__("Instagram request should be retried")
        self.response = response


class InstagramService:
    STORY_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"

    def __init__(self, session: requests.Session | None = None, proxy_url: str | None = None) -> None:
        self.session = session or requests.Session(impersonate="safari15_5")
        self.proxy_url = proxy_url

    # Public API

    def load_post(self, shortcode: str) -> dict[str, Any]:
        raw_post = self._load_raw_post(shortcode)
        if raw_post is None:
            raise LookupError(f"Instagram post not found: {shortcode}")
        return self._normalize_post(raw_post)

    def load_story(self, username: str, story_id: str) -> dict[str, Any]:
        shortcode = self._story_id_to_shortcode(story_id)
        raw_post = self._load_raw_post(shortcode)
        if raw_post is None:
            raise LookupError(f"Instagram story not found: {username}, {story_id}")
        return self._normalize_story(raw_post, story_id)

    def load_user(self, username: str) -> dict[str, Any]:
        raw_user = self._load_raw_user(username)
        if raw_user is None:
            raise LookupError(f"Instagram user not found: {username}")
        return self._normalize_user(raw_user)

    # Network helpers

    @staticmethod
    def _try_methods(methods: Iterable[Callable[[], T | None]]) -> T | None:
        rate_limit_error = None
        for method in methods:
            try:
                result = method()
            except InstagramRateLimitError as error:
                rate_limit_error = error
                continue
            if result is not None:
                return result
        if rate_limit_error is not None:
            raise rate_limit_error
        return None

    def _request(
        self,
        method: HttpMethod,
        url: str,
        headers: dict[str, str],
        data: dict[str, str] | None = None,
    ) -> requests.Response | None:
        try:
            return self._request_with_retry(method, url, headers, data=data)
        except InstagramRetryableError as error:
            response = error.response
            if response is not None and response.status_code == 429:
                raise InstagramRateLimitError(response.headers.get("Retry-After"))
            return None

    @retry(
        stop=stop_after_attempt(4),
        wait=wait_exponential(multiplier=1, min=1, max=30),
        retry=retry_if_exception_type(InstagramRetryableError),
        reraise=True,
    )
    def _request_with_retry(
        self,
        method: HttpMethod,
        url: str,
        headers: dict[str, str],
        data: dict[str, str] | None = None,
    ) -> requests.Response | None:
        try:
            response = self.session.request(
                method,
                url,
                headers=headers,
                timeout=30,
                proxy=self.proxy_url,
                data=data,
            )
        except requests.RequestsError as error:
            raise InstagramRetryableError() from error

        if response.status_code == 429 or response.status_code in {500, 502, 503, 504}:
            raise InstagramRetryableError(response)

        try:
            response.raise_for_status()
        except requests.RequestsError:
            return None
        return response

    @classmethod
    def _story_id_to_shortcode(cls, story_id: str) -> str:
        story_id = str(story_id)
        value = int(story_id)
        shortcode = ""
        while value > 0:
            value, remainder = divmod(value, 64)
            shortcode = cls.STORY_ALPHABET[remainder] + shortcode
        return shortcode

    @classmethod
    def _shortcode_to_timestamp(cls, shortcode: str) -> int | None:
        value = 0
        for char in shortcode:
            try:
                digit = cls.STORY_ALPHABET.index(char)
            except ValueError:
                return None
            value = value * 64 + digit
        timestamp_ms = (value >> 23) + INSTAGRAM_EPOCH_MS
        return timestamp_ms // 1000 if value else None

    def _load_raw_post(self, shortcode: str) -> dict[str, Any] | None:
        raw_post = self._try_methods(
            (
                lambda: self._load_main_post(shortcode),
                lambda: self._load_graphql_post(shortcode),
                lambda: self._load_embed_post(shortcode),
            )
        )
        if raw_post is not None:
            taken_at = raw_post.get("taken_at") or raw_post.get("taken_at_timestamp")
            raw_post["taken_at"] = taken_at or self._shortcode_to_timestamp(shortcode)
        return raw_post

    def _load_main_post(self, shortcode: str) -> dict[str, Any] | None:
        response = self._request(
            "GET",
            f"https://www.instagram.com/p/{shortcode}/",
            EMBED_HEADERS,
        )
        if response is None:
            return None
        return self._parse_post_page_payload(response.text, shortcode)

    def _load_graphql_post(self, shortcode: str) -> dict[str, Any] | None:
        bootstrap = self._request("GET", "https://www.instagram.com/", EMBED_HEADERS)
        if bootstrap is None:
            return None

        lsd_match = re.search(r'"LSD".*?"token":"([^"]+)"', bootstrap.text)
        lsd = lsd_match.group(1) if lsd_match else None
        headers = {
            **GRAPHQL_HEADERS,
            "accept": "application/json, text/javascript, */*; q=0.01",
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://www.instagram.com",
            "referer": f"https://www.instagram.com/p/{shortcode}/",
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-origin",
            "X-ASBD-ID": "129477",
            "X-IG-D": "www",
        }
        if lsd:
            headers["X-FB-LSD"] = lsd

        variables = json.dumps({"shortcode": shortcode}, separators=(",", ":"))
        data = {
            "doc_id": GRAPHQL_QUERY_ID,
            "variables": variables,
            "fb_api_caller_class": "RelayModern",
            "fb_api_req_friendly_name": "PolarisPostActionLoadPostQueryQuery",
            "server_timestamps": "true",
        }
        if lsd:
            data["lsd"] = lsd

        response = self._request(
            "POST",
            "https://www.instagram.com/graphql/query/",
            headers,
            data=data,
        )
        if response is None:
            return None
        response_json = response.json()
        try:
            items = (
                response_json.get("data", {})
                .get("xdt_api__v1__media__shortcode__web_info", {})
                .get("items")
            )
        except (AttributeError, TypeError):
            return None
        return items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else None

    def _load_embed_post(self, shortcode: str) -> dict[str, Any] | None:
        response = self._request(
            "GET",
            f"https://www.instagram.com/p/{shortcode}/embed/captioned",
            EMBED_HEADERS,
        )
        if response is None:
            return None
        return self._extract_raw_post(self._parse_embed_payload(response.text))

    def _load_raw_user(self, username: str) -> dict[str, Any] | None:
        return self._try_methods(
            (
                lambda: self._load_embed_user(username),
                lambda: self._load_profile_user(username),
                lambda: self._load_api_user(username),
            )
        )

    def _load_embed_user(self, username: str) -> dict[str, Any] | None:
        response = self._request("GET", f"https://www.instagram.com/{username}/embed", EMBED_HEADERS)
        if response is None:
            return None

        match = re.search(r'contextJSON":"((?:\\.|[^"])*)"', response.text)
        if not match:
            return None
        try:
            context = json.loads(json.loads(f'"{match.group(1)}"')).get("context", {})
        except json.JSONDecodeError:
            return None
        return context if isinstance(context, dict) else None

    def _load_profile_user(self, username: str) -> dict[str, Any] | None:
        response = self._request("GET", f"https://www.instagram.com/{username}/", EMBED_HEADERS)
        if response is None:
            return None

        for script in re.findall(
            r"<script\b[^>]*(?:data-sjs|type=[\"']application/json[\"'])[^>]*>(.*?)</script>",
            response.text,
            re.DOTALL | re.IGNORECASE,
        ):
            try:
                payload = json.loads(script)
            except json.JSONDecodeError:
                continue

            user = self._find_nested_user(payload)
            if user is not None:
                return user
        return None

    @staticmethod
    def _find_nested_user(payload: Any) -> dict[str, Any] | None:
        if isinstance(payload, dict):
            user = payload.get("xig_user_by_username")
            if isinstance(user, dict):
                return user
            for value in payload.values():
                found = InstagramService._find_nested_user(value)
                if found is not None:
                    return found
        elif isinstance(payload, list):
            for value in payload:
                found = InstagramService._find_nested_user(value)
                if found is not None:
                    return found
        return None

    def _load_api_user(self, username: str) -> dict[str, Any] | None:
        return self._try_methods(
            lambda: self._load_api_user_host(username, host)
            for host in USER_API_HOSTS
        )

    def _load_api_user_host(self, username: str, host: str) -> dict[str, Any] | None:
        response = self._request(
            "GET",
            f"https://{host}/api/v1/users/web_profile_info/"
            f"?username={quote_plus(username)}",
            USER_HEADERS,
        )
        if response is None:
            return None
        try:
            user = response.json().get("data", {}).get("user")
        except (TypeError, ValueError):
            user = None
        return user if isinstance(user, dict) else None

    # Parsing helpers

    @staticmethod
    def _parse_embed_payload(html: str) -> dict[str, Any] | None:
        for encoded in re.findall(r'"contextJSON":"((?:\\.|[^"\\])*)"', html):
            try:
                parsed = json.loads(json.loads(f'"{encoded}"'))
            except (TypeError, json.JSONDecodeError):
                continue
            if isinstance(parsed, dict) and (
                "gql_data" in parsed or "shortcode_media" in parsed
            ):
                return parsed

        # Some image embeds omit contextJSON but expose the media on the Embed node.
        embed = re.search(r'<div\b(?=[^>]*class="[^"]*\bEmbed\b)([^>]*)>', html)
        if embed:
            attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', embed.group(1)))
            media_id = attrs.get("data-media-id")
            media_type = attrs.get("data-media-type")
            # Select the media image rather than the profile avatar.
            image_urls = re.findall(r'<img\b[^>]*src="(https?://[^"]+)"', html)
            image_url = next(
                (
                    url
                    for url in image_urls
                    if "/v/t51." in url and "s150x150" not in url
                ),
                None,
            )
            if media_id and media_type == "GraphImage" and image_url:
                permalink_match = re.search(
                    r'/p/([^/?]+)', attrs.get("data-permalink", "")
                )
                return {
                    "shortcode": permalink_match.group(1) if permalink_match else None,
                    "taken_at": None,
                    "owner": {"id": attrs.get("data-owner-id")},
                    "display_url": unescape(image_url),
                    "display_resources": [
                        {
                            "src": unescape(image_url),
                            "config_width": 1080,
                            "config_height": 1080,
                        }
                    ],
                }

        return None

    @staticmethod
    def _extract_raw_post(parsed: dict[str, Any] | None) -> dict[str, Any] | None:
        if not parsed:
            return None
        if isinstance(parsed.get("shortcode_media"), dict):
            return parsed["shortcode_media"]
        gql_data = parsed.get("gql_data")
        if isinstance(gql_data, dict) and isinstance(gql_data.get("shortcode_media"), dict):
            return gql_data["shortcode_media"]
        if parsed.get("display_resources"):
            return parsed
        return None

    @staticmethod
    def _find_nested_post(payload: Any, shortcode: str) -> dict[str, Any] | None:
        if isinstance(payload, dict):
            if payload.get("code") == shortcode and "taken_at" in payload:
                return payload
            for value in payload.values():
                found = InstagramService._find_nested_post(value, shortcode)
                if found is not None:
                    return found
        elif isinstance(payload, list):
            for value in payload:
                found = InstagramService._find_nested_post(value, shortcode)
                if found is not None:
                    return found
        return None

    @staticmethod
    def _parse_post_page_payload(html: str, shortcode: str) -> dict[str, Any] | None:
        for script in re.findall(
            r"<script\b[^>]*>(.*?)</script>", html, re.DOTALL | re.IGNORECASE
        ):
            try:
                payload = json.loads(script)
            except json.JSONDecodeError:
                continue
            post = InstagramService._find_nested_post(payload, shortcode)
            if post is not None:
                return post
        return None

    # Normalization helpers

    @staticmethod
    def _coerce_int(value: Any) -> Any:
        return int(value) if isinstance(value, str) and value.isdigit() else value

    @staticmethod
    def _normalize_user_data(source: dict[str, Any], id_field: str) -> dict[str, Any]:
        return {
            "full_name": unicodedata.normalize("NFC", source.get("full_name", "")),
            "username": source.get("username", ""),
            "pk": InstagramService._coerce_int(source.get(id_field)),
            "profile_pic_url": source.get("profile_pic_url", ""),
        }

    @staticmethod
    def _normalize_user(source: dict[str, Any]) -> dict[str, Any]:
        id_field = next(
            (field for field in ("owner_id", "pk", "id") if field in source),
            "id",
        )
        return {"user": InstagramService._normalize_user_data(source, id_field)}

    @staticmethod
    def _normalize_caption(raw_post: dict[str, Any]) -> str:
        if "edge_media_to_caption" in raw_post:
            edges = raw_post["edge_media_to_caption"].get("edges") or []
            if edges:
                return edges[0].get("node", {}).get("text", "") or ""
            return ""

        caption = raw_post.get("caption")
        if isinstance(caption, dict):
            return caption.get("text", "") or ""
        return ""

    @staticmethod
    def _normalize_media_child(child: dict[str, Any]) -> dict[str, Any]:
        child = child.get("node", child)

        if "video_versions" in child and child["video_versions"]:
            return {"video_versions": child["video_versions"]}
        if "image_versions2" in child and child["image_versions2"]:
            return {"image_versions2": child["image_versions2"]}
        if child.get("is_video") and (child.get("video_url") or child.get("display_resources")):
            dimensions = child.get("dimensions") or {}
            resources = child.get("display_resources") or []
            versions = ([
                {
                    "url": child["video_url"],
                    "width": dimensions.get("width"),
                    "height": dimensions.get("height"),
                }
            ] if child.get("video_url") else [
                {
                    "url": resource.get("src"),
                    "width": resource.get("config_width"),
                    "height": resource.get("config_height"),
                }
                for resource in resources
                if isinstance(resource, dict) and resource.get("src")
            ])
            return {
                "video_versions": versions
            }
        if child.get("display_resources"):
            return {
                "image_versions2": {
                    "candidates": [
                        {
                            "url": resource.get("src"),
                            "width": resource.get("config_width"),
                            "height": resource.get("config_height"),
                        }
                        for resource in child["display_resources"]
                        if isinstance(resource, dict) and resource.get("src")
                    ]
                }
            }
        raise ValueError("Unsupported Instagram media payload")

    @classmethod
    def _normalize_carousel_media(cls, raw_post: dict[str, Any]) -> list[dict[str, Any]]:
        sidecar = raw_post.get("edge_sidecar_to_children")
        if isinstance(sidecar, dict):
            edges = sidecar.get("edges") or []
            return [cls._normalize_media_child(edge) for edge in edges if isinstance(edge, dict)]

        carousel_media = raw_post.get("carousel_media")
        if isinstance(carousel_media, list) and carousel_media:
            return [cls._normalize_media_child(child) for child in carousel_media if isinstance(child, dict)]

        return [cls._normalize_media_child(raw_post)]

    @classmethod
    def _normalize_story_media(cls, raw_post: dict[str, Any]) -> dict[str, Any]:
        return cls._normalize_carousel_media(raw_post)[0]

    @classmethod
    def _normalize_post(cls, raw_post: dict[str, Any]) -> dict[str, Any]:
        shortcode = raw_post.get("shortcode") or raw_post.get("code")
        taken_at = raw_post.get("taken_at")
        owner = raw_post.get("owner") or raw_post.get("user") or {}
        if not isinstance(owner, dict):
            owner = {}

        return {
            "items": [
                {
                    "code": shortcode,
                    "user": cls._normalize_user_data(owner, "id"),
                    "caption": {"text": cls._normalize_caption(raw_post)},
                    "carousel_media": cls._normalize_carousel_media(raw_post),
                    "taken_at": cls._coerce_int(taken_at),
                }
            ]
        }

    @classmethod
    def _normalize_story(cls, raw_post: dict[str, Any], story_id: str) -> dict[str, Any]:
        media = cls._normalize_story_media(raw_post)
        taken_at = raw_post.get("taken_at")
        media_type = 1 if "image_versions2" in media else 2

        owner = raw_post.get("owner") or raw_post.get("user") or {}
        if not isinstance(owner, dict):
            owner = {}
        owner_id = owner.get("id") or owner.get("pk") or owner.get("owner_id")
        media_id = raw_post.get("id") or raw_post.get("pk")
        if media_type == 1 and not media_id:
            media_id = f"{story_id}_{owner_id}" if owner_id else story_id

        return {
            **media,
            "id": story_id if media_type == 2 else media_id,
            "media_type": media_type,
            "taken_at": cls._coerce_int(taken_at),
        }


def create_app() -> Flask:
    app = Flask(__name__)
    app.config.from_mapping(
        CACHE_TYPE=os.environ.get("CACHE_TYPE", "RedisCache"),
        CACHE_REDIS_HOST=os.environ.get("REDIS_HOST", "localhost"),
        CACHE_REDIS_PORT=int(os.environ.get("REDIS_PORT", "6379")),
        CACHE_REDIS_DB=int(os.environ.get("REDIS_DB", "0")),
        PROXY_URL=os.environ.get("PROXY_URL", ""),
        CACHE_KEY_PREFIX="instaproxy:v2:",
        CACHE_DEFAULT_TIMEOUT=DEFAULT_POST_TTL_SECONDS,
    )
    cache.init_app(app)
    service = InstagramService(proxy_url=app.config["PROXY_URL"] or None)

    @cache.memoize(timeout=DEFAULT_POST_TTL_SECONDS)
    def get_post(shortcode: str) -> dict[str, Any]:
        return service.load_post(shortcode)

    @cache.memoize(timeout=DEFAULT_USER_TTL_SECONDS)
    def get_user(username: str) -> dict[str, Any]:
        return service.load_user(username)

    @cache.memoize(timeout=DEFAULT_STORY_TTL_SECONDS)
    def get_story(username: str, story_id: str) -> dict[str, Any]:
        return service.load_story(username, story_id)

    @app.get("/instagram/p/<shortcode>")
    def get_post_handler(shortcode: str) -> Response:
        return Response(json.dumps(get_post(shortcode)), mimetype="application/json")

    @app.get("/instagram/s/<username>/<story_id>")
    def get_story_handler(username: str, story_id: str) -> Response:
        return Response(json.dumps(get_story(username, story_id)), mimetype="application/json")

    @app.get("/instagram/u/<username>")
    def get_user_handler(username: str) -> Response:
        return Response(json.dumps(get_user(username)), mimetype="application/json")

    @app.errorhandler(LookupError)
    def handle_lookup_error(error: LookupError) -> Response:
        return Response(json.dumps({"error": str(error)}), status=404, mimetype="application/json")

    @app.errorhandler(InstagramRateLimitError)
    def handle_rate_limit_error(error: InstagramRateLimitError) -> Response:
        headers = {}
        if error.retry_after:
            headers["Retry-After"] = error.retry_after
        return Response(
            json.dumps({"error": str(error)}),
            status=429,
            headers=headers,
            mimetype="application/json",
        )

    return app


app = create_app()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port)
