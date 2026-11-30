from __future__ import annotations

import time
import json
import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import requests

from config import config
from database import db, normalize_timestamp


class InstagramError(RuntimeError):
    def __init__(self, message, status=None, transient=False, *, code=None, subcode=None,
                 error_type=None, fbtrace_id=None, retry_after=None, category=None):
        super().__init__(message)
        self.status, self.transient = status, transient
        self.code, self.subcode = code, subcode
        self.error_type, self.fbtrace_id = error_type, fbtrace_id
        self.retry_after, self.category = retry_after, category


class InstagramAPI:
    RATE_LIMIT_CODES = {4, 17, 32, 341, 613, 80001, 80002}
    SECURITY_CODES = {3, 10, 102, 190, 368, 458, 459, 460, 463, 464, 467, 492}

    def __init__(self, session=None, database=None):
        self.session = session or requests.Session()
        self.db = database or db
        self.base = config.graph_base

    @staticmethod
    def _safe_endpoint(path):
        parsed = urlsplit(path)
        path_only = parsed.path if parsed.scheme else str(path).split("?", 1)[0]
        return re.sub(r"(?<![A-Za-z])\d{8,}(?![A-Za-z])", "<id>", path_only)[:200]

    @staticmethod
    def _safe_message(value):
        message = str(value or "")[:1000]
        message = re.sub(r"(?i)(access_token|appsecret_proof|client_secret|authorization)\s*[=:]\s*[^&\s,;]+", r"\1=[REDACTED]", message)
        message = re.sub(r"(?i)Bearer\s+[A-Za-z0-9._-]+", "Bearer [REDACTED]", message)
        message = re.sub(r"\b(?:EA[A-Za-z0-9]{20,}|IG[A-Za-z0-9]{20,})\b", "[REDACTED]", message)
        for secret in (config.instagram_token, config.meta_app_secret, config.worker_shared_secret, config.dashboard_api_key):
            if secret:
                message = message.replace(secret, "[REDACTED]")
        return message

    @staticmethod
    def _as_int(value):
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _usage_headers(headers):
        result = {}
        for header in ("x-app-usage", "x-business-use-case-usage", "x-instagram-graph-api-business-use-case-usage"):
            raw = headers.get(header)
            if not raw:
                continue
            try:
                value = json.loads(raw)
            except (TypeError, ValueError):
                continue
            fields = {"call_count", "total_time", "total_cputime", "estimated_time_to_regain_access", "type"}
            def collect(value, found):
                if isinstance(value, dict):
                    picked = {k: v for k, v in value.items() if k in fields and isinstance(v, (str, int, float, bool))}
                    if picked:
                        found.append(picked)
                    else:
                        for child in value.values():
                            collect(child, found)
                elif isinstance(value, list):
                    for child in value:
                        collect(child, found)
            found = []
            collect(value, found)
            if found:
                result[header] = found
        return result

    @staticmethod
    def _retry_after(headers):
        value = headers.get("Retry-After")
        if value:
            try:
                return max(0, int(value))
            except (TypeError, ValueError):
                try:
                    return max(0, int((parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()))
                except (TypeError, ValueError, OverflowError):
                    pass
        for value in InstagramAPI._usage_headers(headers).values():
            queue = value if isinstance(value, list) else [value]
            for item in queue:
                if isinstance(item, dict) and item.get("estimated_time_to_regain_access") is not None:
                    return max(0, int(item["estimated_time_to_regain_access"]) * 60)
        return None

    def _record(self, **event):
        self.db.record_meta_api_event(**event)

    def _raise_security_circuit(self, *, code, subcode, message, fbtrace_id, status):
        self.db.open_meta_circuit(
            "meta_permission_or_security_error", code=code, subcode=subcode, fbtrace_id=fbtrace_id
        )
        raise InstagramError(
            f"Meta circuit opened (HTTP {status}, code {code}, subcode {subcode})",
            status, False, code=code, subcode=subcode, error_type="OAuthException",
            fbtrace_id=fbtrace_id, category="security",
        )

    def _request(self, method, path, *, params=None, data=None, retry=True):
        allowed, reason = self.db.meta_gate()
        if not allowed:
            raise InstagramError(f"Meta request blocked by {reason}", category=reason)
        if not config.instagram_token:
            raise InstagramError("Instagram access token is not configured")
        if config.max_instagram_requests_day and self.db.instagram_api_requests_today() >= config.max_instagram_requests_day:
            raise InstagramError("Configured central Instagram request budget reached", category="request_budget")
        url = path if path.startswith("https://") else f"{self.base}/{path.lstrip('/')}"
        if urlsplit(url).netloc.casefold() != urlsplit(self.base).netloc.casefold():
            raise InstagramError("Blocked a non-Graph API URL", category="unsafe_url")
        endpoint = self._safe_endpoint(path)
        headers = {"Authorization": f"Bearer {config.instagram_token}"}
        tries = config.max_retries if retry else 0
        for attempt in range(tries + 1):
            try:
                response = self.session.request(method, url, params=params, data=data, headers=headers, timeout=30)
                response_headers = getattr(response, "headers", {}) or {}
                usage = self._usage_headers(response_headers)
                if response.ok:
                    self._record(method=method, endpoint=endpoint, http_status=response.status_code, usage_headers=usage)
                    return response.json()
                try:
                    payload = response.json()
                    body = payload.get("error", {}) if isinstance(payload, dict) else {}
                    if not isinstance(body, dict):
                        body = {}
                except ValueError:
                    body = {}
                code = response.status_code
                graph_code = self._as_int(body.get("code"))
                subcode = self._as_int(body.get("error_subcode"))
                message = self._safe_message(body.get("message"))
                fbtrace_id = self._safe_message(body.get("fbtrace_id"))[:100]
                rate_limited = code == 429 or graph_code in self.RATE_LIMIT_CODES
                security = code in (401, 403) or graph_code in self.SECURITY_CODES or (graph_code is not None and 200 <= graph_code <= 299)
                self._record(
                    method=method, endpoint=endpoint, http_status=code,
                    error_type=self._safe_message(body.get("type"))[:100],
                    error_code=graph_code if isinstance(graph_code, int) else None,
                    error_subcode=subcode if isinstance(subcode, int) else None,
                    error_message=message, fbtrace_id=fbtrace_id, usage_headers=usage,
                )
                if security:
                    self._raise_security_circuit(code=graph_code, subcode=subcode, message=message, fbtrace_id=fbtrace_id, status=code)
                if rate_limited:
                    retry_after = self._retry_after(response_headers)
                    if retry_after is None:
                        self.db.open_meta_circuit("rate_limit_reset_not_supplied", code=graph_code, subcode=subcode, fbtrace_id=fbtrace_id)
                    else:
                        until = (datetime.now(timezone.utc) + timedelta(seconds=retry_after)).isoformat()
                        self.db.set_meta_cooldown(until)
                    raise InstagramError(
                        f"Meta rate limit (HTTP {code}, code {graph_code}, subcode {subcode})",
                        code, True, code=graph_code, subcode=subcode, error_type=body.get("type"),
                        fbtrace_id=fbtrace_id, retry_after=retry_after, category="rate_limit",
                    )
                transient = code >= 500 or body.get("is_transient") is True or graph_code in (1, 2, 341)
                if transient and attempt < tries:
                    time.sleep(min(2 ** attempt, 12))
                    continue
                if not transient and code >= 400:
                    raise InstagramError(
                        f"Meta API request failed (HTTP {code}, code {graph_code}, subcode {subcode})",
                        code, False, code=graph_code, subcode=subcode,
                        error_type=body.get("type"), fbtrace_id=fbtrace_id, category="request_error",
                    )
                raise InstagramError(f"Meta API temporary failure (HTTP {code}, code {graph_code})", code, transient,
                                     code=graph_code, subcode=subcode, error_type=body.get("type"), fbtrace_id=fbtrace_id)
            except InstagramError:
                raise
            except requests.RequestException as exc:
                self._record(method=method, endpoint=endpoint, error_type=type(exc).__name__)
                if attempt < tries:
                    time.sleep(min(2 ** attempt, 12)); continue
                raise InstagramError(f"Instagram network error: {type(exc).__name__}", transient=True) from None
        raise InstagramError("Instagram request retries exhausted", transient=True)

    def pages(self, path, params=None):
        params = dict(params or {})
        for _ in range(config.max_pages):
            payload = self._request("GET", path, params=params)
            yield from payload.get("data", [])
            next_url = payload.get("paging", {}).get("next")
            if not next_url:
                break
            path, params = next_url, {}

    def media(self):
        fields = "id,caption,media_type,media_product_type,timestamp,comments_count"
        for i, item in enumerate(self.pages(f"{config.instagram_user_id}/media", {"fields": fields, "limit": 50})):
            if i >= config.max_media:
                break
            yield item

    def recent_reels(self, limit=None):
        """Return only the newest configured number of Reels within the bounded media window."""
        limit = config.max_recent_reels if limit is None else max(0, int(limit))
        if limit == 0:
            return
        count = 0
        for item in self.media():
            if str(item.get("media_product_type") or "").upper() != "REELS":
                continue
            yield item
            count += 1
            if count >= limit:
                break

    def comments(self, media_id):
        fields = "id,text,timestamp,from{id,username},username,parent_id,hidden,replies{id,text,timestamp,from{id,username},username,parent_id,hidden}"
        # Instagram returns comments newest-first by default. Since its comments
        # edge has no timestamp filter, stop paging once we cross the configured
        # start date instead of fetching the post's full history.
        comments_seen = 0
        old_comment_boundary = None
        for comment in self.pages(f"{media_id}/comments", {"fields": fields, "limit": 50}):
            comments_seen += 1
            timestamp = normalize_timestamp(comment.get("timestamp"))
            is_recent = bool(timestamp and timestamp >= config.comment_cutoff_utc)
            if is_recent:
                yield comment
            elif old_comment_boundary is None:
                # Check a bounded page of older parent threads too: someone may
                # have replied to an old comment today.
                old_comment_boundary = comments_seen
            # The media comments edge returns top-level comments. Their replies
            # are expanded separately and become individual work items.
            parent_id = str(comment["id"])
            parent_text = (comment.get("text") or "").strip()[:700]
            expanded_replies = comment.get("replies")
            replies = self.replies(parent_id, existing=expanded_replies) if isinstance(expanded_replies, dict) else []
            chronological = sorted(
                replies,
                key=lambda item: normalize_timestamp(item.get("timestamp")) or "",
            )
            for reply in chronological:
                reply_timestamp = normalize_timestamp(reply.get("timestamp"))
                if not reply_timestamp or reply_timestamp < config.comment_cutoff_utc:
                    continue
                if str(reply.get("id", "")) == parent_id:
                    continue
                reply["parent_id"] = parent_id
                reply["parent_is_own"] = self.is_own(comment)
                history = [
                    item for item in chronological
                    if str(item.get("id", "")) != str(reply.get("id", ""))
                    and normalize_timestamp(item.get("timestamp"))
                    and normalize_timestamp(item.get("timestamp")) <= reply_timestamp
                ]
                history = history[-3:]
                thread_parts = [f"کامنت اصلی: {parent_text}"]
                if history:
                    thread_parts.append("پاسخ‌های قبلی در همین گفتگو:\n" + "\n".join(
                        f"{'سام' if self.is_own(item) else 'مخاطب'}: {(item.get('text') or '').strip()[:350]}"
                        for item in history
                    ))
                reply["thread_context"] = "\n".join(thread_parts)[:1600]
                yield reply
            if old_comment_boundary is not None and comments_seen >= old_comment_boundary + 49:
                break

    def comment(self, comment_id):
        return self._request("GET", str(comment_id), params={
            "fields": "id,text,timestamp,from{id,username},username,parent_id,hidden,media{id}"
        })

    def media_details(self, media_id):
        return self._request("GET", str(media_id), params={
            "fields": "id,caption,media_type,timestamp,comments_count"
        })

    def replies(self, comment_id, existing=None):
        if isinstance(existing, dict) and isinstance(existing.get("data"), list):
            found = list(existing["data"])
            next_url = existing.get("paging", {}).get("next")
            if next_url:
                found.extend(self.pages(next_url))
            return found
        return list(self.pages(f"{comment_id}/replies", {"fields": "id,text,timestamp,from{id,username},username,parent_id,hidden", "limit": 50}))

    @staticmethod
    def is_own(item):
        author = item.get("from") or {}
        return (str(author.get("id", "")) == config.instagram_user_id and bool(config.instagram_user_id)) or (item.get("username") or author.get("username", "")).casefold() == "samienergy"

    def creator_replies(self, comment_id, existing=None):
        if isinstance(existing, dict) and isinstance(existing.get("data"), list):
            found = list(existing["data"])
            next_url = existing.get("paging", {}).get("next")
            if next_url:
                found.extend(self.pages(next_url))
        else:
            found = self.replies(comment_id)
        result = []
        for item in found:
            author = item.get("from") or {}
            own = (str(author.get("id", "")) == config.instagram_user_id and bool(config.instagram_user_id)) or (item.get("username") or author.get("username", "")).casefold() == "samienergy"
            if own: result.append(item)
        return result

    def already_replied(self, comment_id, reply_text=None, existing=None):
        replies = self.creator_replies(comment_id, existing)
        return any(not reply_text or (item.get("text") or "").strip() == reply_text.strip() for item in replies)

    def publish_reply(self, comment_id, message):
        return self._request("POST", f"{comment_id}/replies", data={"message": message}, retry=False)
