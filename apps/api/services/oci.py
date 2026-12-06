"""向任何 OCI registry 問 image 的資訊（BYOR，specs/application.md §私有 registry）。

做兩件事：把 tag 換成 digest（之後一律用 digest，tag 再被推別的東西也不影響已部署的版本），
以及讀出 image 支援哪些平台（部署前和 k3s 節點比對）。不下載 layer，只讀 manifest 與 config。

純函式 + 同步 httpx：app 用 `asyncio.to_thread` 呼叫，worker 只用 `parse`。

## registry 的登入方式

1. 先不帶憑證打；回 `401` 時看 `WWW-Authenticate`：
   - `Bearer realm=…,service=…,scope=…`（Docker Hub、GHCR、ECR、Harbor…）：拿帳密向 realm 換短期 token 再打
   - `Basic`：直接帶帳密再打
2. 公開 image 不需要憑證（Docker Hub 也要換 token，只是不帶帳密）。
"""

from __future__ import annotations

import base64
import hashlib
import re
from dataclasses import dataclass

import httpx

DOCKER_HUB = "docker.io"
_DOCKER_HUB_ALIASES = {"docker.io", "index.docker.io", "registry-1.docker.io", "registry.hub.docker.com"}
_INDEX_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)
_MANIFEST_TYPES = (
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)
_ACCEPT = ", ".join(_INDEX_TYPES + _MANIFEST_TYPES)
_MAX_DOCUMENT_BYTES = 4 * 1024 * 1024
_HOST = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?::[0-9]{1,5})?$")
_PATH_COMPONENT = re.compile(r"^[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*$")
_TAG = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
#: 平台自己的服務名。image 主機寫這些 = 想讓 app 去打內部服務，不是 registry。
_FORBIDDEN_HOSTS = {"postgres", "redis", "app", "worker", "registry"}


class ImageError(Exception):
    """`reason` ∈ INVALID / NOT_FOUND / UNAUTHORIZED / UNREACHABLE / UNSUPPORTED。"""

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class ImageName:
    host: str              # docker.io、ghcr.io、localhost:6000…
    repository: str        # library/nginx、me/app
    tag: str | None
    digest: str | None

    @property
    def reference(self) -> str:
        """問 registry 時用的：有 digest 用 digest，否則 tag。"""
        return self.digest or self.tag or ""

    def pinned(self, digest: str) -> str:
        return f"{self.host}/{self.repository}@{digest}"


def normalize_host(host: str) -> str:
    host = host.strip().lower()
    return DOCKER_HUB if host in _DOCKER_HUB_ALIASES else host


def valid_host(host: str) -> bool:
    return bool(_HOST.match(host)) and host.split(":")[0] not in _FORBIDDEN_HOSTS


def parse(value: str) -> ImageName:
    """`ghcr.io/me/app:v1`、`me/app@sha256:…`、`nginx:1.27`（= docker.io/library/nginx:1.27）。

    tag 與 digest 至少一個（不幫你補 `latest`：部署哪個版本要說清楚）。兩個都有時以 digest 為準。
    """
    value = value.strip()
    rest, _, digest = value.partition("@")
    digest = digest or None
    if digest is not None and not _DIGEST.match(digest):
        raise ImageError("the digest must be sha256:<64 lowercase hex>", "INVALID")
    tag = None
    slash = rest.rfind("/")
    colon = rest.rfind(":")
    if colon > slash:
        rest, tag = rest[:colon], rest[colon + 1:]
        if not _TAG.match(tag):
            raise ImageError(f"tag {tag!r} is not valid", "INVALID")
    parts = rest.split("/")
    if len(parts) > 1 and ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost"):
        host, path = normalize_host(parts[0]), parts[1:]
    else:
        host, path = DOCKER_HUB, parts
    if host == DOCKER_HUB and len(path) == 1:
        path = ["library", *path]
    if not valid_host(host):
        raise ImageError(f"registry host {host!r} is not valid", "INVALID")
    if not path or not all(_PATH_COMPONENT.match(p) for p in path):
        raise ImageError("the repository name must be lowercase letters, digits and . _ - separated by /",
                         "INVALID")
    if tag is None and digest is None:
        raise ImageError("add a tag (:v1) or a digest (@sha256:…) so it is clear which version to deploy",
                         "INVALID")
    return ImageName(host=host, repository="/".join(path), tag=tag, digest=digest)


def docker_config_json(host: str, username: str, password: str) -> str:
    """k3s 的 pull secret（`kubernetes.io/dockerconfigjson`）內容。"""
    import json

    key = "https://index.docker.io/v1/" if host == DOCKER_HUB else host
    auth = base64.b64encode(f"{username}:{password}".encode()).decode()
    return json.dumps({"auths": {key: {"username": username, "password": password, "auth": auth}}})


@dataclass(frozen=True)
class ResolvedImage:
    digest: str
    #: 例 ["linux/amd64", "linux/arm64"]。
    platforms: list[str]


def _normalize_arch(value: str) -> str:
    value = value.lower()
    return {"x86_64": "amd64", "aarch64": "arm64"}.get(value, value)


def _platform(os_: str, arch: str, variant: str | None) -> str:
    platform = f"{os_.lower()}/{_normalize_arch(arch)}"
    return f"{platform}/{variant.lower()}" if variant else platform


def platform_matches(platforms: list[str], node_platform: str) -> bool:
    """節點 `linux/arm64` 配 image `linux/arm64` 或 `linux/arm64/v8` 都算。"""
    node_os, _, node_arch = node_platform.partition("/")
    wanted = f"{node_os.lower()}/{_normalize_arch(node_arch)}"
    return any(p == wanted or p.startswith(wanted + "/") for p in platforms)


class RegistryClient:
    def __init__(self, base_url: str, *, username: str | None = None, password: str | None = None,
                 timeout: float = 15.0) -> None:
        self._base = base_url.rstrip("/")
        self._basic = (username, password) if username and password else None
        self._timeout = timeout
        self._token: str | None = None
        self._use_basic = False

    def _get(self, client: httpx.Client, path: str, accept: str | None = None) -> httpx.Response:
        """GET，遇到 401 照 `WWW-Authenticate` 登入一次再打。之後同一個 client 沿用登入結果。

        跨主機的 redirect（blob 常被導到 CDN）httpx 會自動拿掉 Authorization，憑證不會外流。
        """
        def send() -> httpx.Response:
            headers = {"Accept": accept} if accept else {}
            if self._token:
                headers["Authorization"] = f"Bearer {self._token}"
            return client.get(self._base + path, headers=headers,
                              auth=self._basic if self._use_basic else None)

        response = send()
        if response.status_code != 401 or self._token or self._use_basic:
            return response
        scheme, _, params = response.headers.get("www-authenticate", "").partition(" ")
        if scheme.lower() == "bearer":
            self._token = self._fetch_token(client, dict(re.findall(r'(\w+)="([^"]*)"', params)))
        elif scheme.lower() == "basic" and self._basic:
            self._use_basic = True
        else:
            return response
        return send()

    def _fetch_token(self, client: httpx.Client, params: dict[str, str]) -> str:
        realm = params.pop("realm", "")
        if not realm.startswith("https://") and not realm.startswith("http://localhost"):
            raise ImageError("the registry asked for a token from a non-https address", "UNSUPPORTED")
        response = client.get(realm, params=params, auth=self._basic)
        if response.status_code in (401, 403):
            raise ImageError("the registry rejected the credentials", "UNAUTHORIZED")
        if response.status_code >= 400:
            raise ImageError(f"the registry's token service returned {response.status_code}", "UNREACHABLE")
        body = response.json()
        token = body.get("token") or body.get("access_token")
        if not token:
            raise ImageError("the registry's token service returned no token", "UNSUPPORTED")
        return str(token)

    def resolve(self, name: ImageName) -> ResolvedImage:
        """tag 或 digest → 確切的 digest + 平台清單。內容雜湊自己算，不只信 registry 的 header。"""
        try:
            with httpx.Client(timeout=self._timeout, follow_redirects=True) as client:
                manifest, media_type, digest = self._manifest(client, name, name.reference)
                if name.digest is not None and digest != name.digest:
                    raise ImageError(f"the registry returned content for {digest}, not {name.digest}", "INVALID")
                if media_type in _INDEX_TYPES:
                    platforms = sorted({
                        _platform(str(p.get("os") or ""), str(p.get("architecture") or ""), p.get("variant"))
                        for entry in manifest.get("manifests") or []
                        if isinstance(p := entry.get("platform"), dict)
                        and p.get("os") and p.get("os") != "unknown" and p.get("architecture")
                    })
                elif media_type in _MANIFEST_TYPES:
                    config_digest = str((manifest.get("config") or {}).get("digest") or "")
                    config = self._blob(client, name, config_digest)
                    platforms = [_platform(str(config.get("os") or ""), str(config.get("architecture") or ""),
                                           config.get("variant"))] if config.get("os") else []
                else:
                    raise ImageError(f"unsupported manifest type {media_type!r}", "UNSUPPORTED")
        except httpx.HTTPError as exc:
            raise ImageError(f"cannot reach the registry: {type(exc).__name__}", "UNREACHABLE") from exc
        return ResolvedImage(digest=digest, platforms=platforms)

    def _manifest(self, client: httpx.Client, name: ImageName, reference: str) -> tuple[dict, str, str]:
        response = self._get(client, f"/v2/{name.repository}/manifests/{reference}", _ACCEPT)
        self._raise_for(response, f"{name.repository}:{reference}")
        body = response.content
        if len(body) > _MAX_DOCUMENT_BYTES:
            raise ImageError("the manifest is too large", "UNSUPPORTED")
        digest = "sha256:" + hashlib.sha256(body).hexdigest()
        document = response.json()
        media_type = document.get("mediaType") or response.headers.get("content-type", "").split(";")[0].strip()
        return document, media_type, digest

    def _blob(self, client: httpx.Client, name: ImageName, digest: str) -> dict:
        if not _DIGEST.match(digest):
            raise ImageError("the manifest has no config", "UNSUPPORTED")
        response = self._get(client, f"/v2/{name.repository}/blobs/{digest}")
        self._raise_for(response, f"config {digest}")
        body = response.content
        if len(body) > _MAX_DOCUMENT_BYTES or "sha256:" + hashlib.sha256(body).hexdigest() != digest:
            raise ImageError("the image config does not match its digest", "INVALID")
        return response.json()

    @staticmethod
    def _raise_for(response: httpx.Response, what: str) -> None:
        if response.status_code in (401, 403):
            raise ImageError(f"the registry refused access to {what}: add or fix the credentials for this "
                             "registry (POST /v1/registries)", "UNAUTHORIZED")
        if response.status_code == 404:
            raise ImageError(f"{what} does not exist in the registry", "NOT_FOUND")
        if response.status_code >= 400:
            raise ImageError(f"the registry returned {response.status_code} for {what}", "UNREACHABLE")
