"""直接問 Registry 檢查 image（k3s 模式用；Docker 模式仍由 Docker daemon 檢查）。

k3s 由各節點的 containerd 自己拉 image，平台這側沒有 daemon 可以 inspect。
所以發布時改成照 OCI Distribution API 讀 manifest 與 config：

  1. `GET /v2/<repo>/manifests/<digest>`：回應的 `Docker-Content-Digest` 必須就是那個 digest
     （registry 不能把我們要的 digest 換成別的內容）。
  2. 多平台 image（index）→ 挑和節點相同的 `os/arch`；沒有就擋。
  3. `GET /v2/<repo>/blobs/<config digest>`：讀 label 與平台。

**只接受內部 registry 的 image。** image_ref 寫的是主機視角（`localhost:6000/...`），
這裡換成 worker 連得到的位址（`http://registry:5000`）去讀，內容以 digest 為準，換位址不影響身分。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

import httpx

from apps.sandbox.drivers.base import (
    ImageInspectError,
    ImageMetadata,
    ImagePullError,
    OCI_RUNTIME_CONTRACT,
    parse_digest_reference,
)

_INDEX_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)
_MANIFEST_TYPES = (
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)
_ACCEPT = ", ".join(_INDEX_TYPES + _MANIFEST_TYPES)
#: manifest 與 config 都是小 JSON；超過就不是正常的 image。
_MAX_DOCUMENT_BYTES = 4 * 1024 * 1024


def _normalize_arch(value: str) -> str:
    value = value.lower()
    return {"x86_64": "amd64", "aarch64": "arm64"}.get(value, value)


@dataclass(frozen=True)
class RegistryInspector:
    #: image_ref 裡的 registry 名稱（`localhost:6000`）。
    internal_host: str
    #: worker 實際連的位址（`http://registry:5000`）。
    internal_url: str
    #: 節點平台，例 `linux/arm64`。
    node_platform: str
    username: str | None = None
    password: str | None = None
    timeout: float = 30.0

    def inspect(self, image_ref: str) -> ImageMetadata:
        repository, digest = parse_digest_reference(image_ref)
        prefix = self.internal_host + "/"
        if not repository.startswith(prefix):
            raise ImageInspectError(
                f"k3s mode only runs images from the internal registry {self.internal_host}")
        name = repository[len(prefix):]
        auth = (self.username, self.password) if self.username and self.password else None
        try:
            with httpx.Client(base_url=self.internal_url.rstrip("/"), auth=auth,
                              timeout=self.timeout, trust_env=False) as client:
                manifest, media_type, size = self._manifest(client, name, digest)
                if media_type in _INDEX_TYPES:
                    manifest, media_type, size = self._pick_platform(client, name, manifest)
                if media_type not in _MANIFEST_TYPES:
                    raise ImageInspectError(f"unsupported manifest type {media_type!r}")
                config_ref = manifest.get("config") or {}
                config = self._blob(client, name, str(config_ref.get("digest") or ""))
        except httpx.HTTPError as exc:
            raise ImagePullError(f"cannot reach the internal registry: {type(exc).__name__}") from exc

        labels = (config.get("config") or {}).get("Labels") or {}
        contract = labels.get("io.zentra.image-contract")
        if contract != OCI_RUNTIME_CONTRACT:
            raise ImageInspectError(f"image label io.zentra.image-contract must be {OCI_RUNTIME_CONTRACT}")

        image_os = str(config.get("os") or "").lower()
        image_arch = _normalize_arch(str(config.get("architecture") or ""))
        node_os, _, node_arch = self.node_platform.partition("/")
        if not image_os or not image_arch or (image_os, image_arch) != (node_os, _normalize_arch(node_arch)):
            raise ImageInspectError(
                f"image platform {image_os or '?'}/{image_arch or '?'} is incompatible "
                f"with the k3s node {self.node_platform}")
        platform = f"{image_os}/{image_arch}"
        if config.get("variant"):
            platform = f"{platform}/{str(config['variant']).lower()}"

        layers = manifest.get("layers") or []
        layer_bytes = sum(int(layer.get("size") or 0) for layer in layers if isinstance(layer, dict))
        return ImageMetadata(
            image_ref=image_ref,
            digest=digest,
            repo_digests=(image_ref,),
            platform=platform,
            size_bytes=layer_bytes + size,
            runtime_contract=contract,
            image_id=str(config_ref.get("digest")),
        )

    def _manifest(self, client: httpx.Client, name: str, digest: str) -> tuple[dict, str, int]:
        response = client.get(f"/v2/{name}/manifests/{digest}", headers={"Accept": _ACCEPT})
        if response.status_code == 404:
            raise ImageInspectError(f"{name}@{digest} is not in the internal registry")
        if response.status_code >= 400:
            raise ImagePullError(f"registry returned {response.status_code} for the manifest")
        body = response.content
        if len(body) > _MAX_DOCUMENT_BYTES:
            raise ImageInspectError("manifest is too large")
        # 內容本身的雜湊才算數；header 只是 registry 的說法。
        actual = "sha256:" + hashlib.sha256(body).hexdigest()
        if actual != digest:
            raise ImageInspectError(f"registry content does not match {digest} (got {actual})")
        media_type = response.headers.get("content-type", "").split(";")[0].strip()
        document = response.json()
        media_type = document.get("mediaType") or media_type
        return document, media_type, len(body)

    def _pick_platform(self, client: httpx.Client, name: str, index: dict) -> tuple[dict, str, int]:
        node_os, _, node_arch = self.node_platform.partition("/")
        for entry in index.get("manifests") or []:
            platform = entry.get("platform") or {}
            if (str(platform.get("os")).lower() == node_os
                    and _normalize_arch(str(platform.get("architecture"))) == _normalize_arch(node_arch)):
                return self._manifest(client, name, str(entry.get("digest")))
        raise ImageInspectError(f"image has no {self.node_platform} variant")

    def _blob(self, client: httpx.Client, name: str, digest: str) -> dict:
        if not digest.startswith("sha256:"):
            raise ImageInspectError("manifest has no config digest")
        response = client.get(f"/v2/{name}/blobs/{digest}")
        if response.status_code >= 400:
            raise ImageInspectError(f"registry returned {response.status_code} for the image config")
        body = response.content
        if len(body) > _MAX_DOCUMENT_BYTES:
            raise ImageInspectError("image config is too large")
        if "sha256:" + hashlib.sha256(body).hexdigest() != digest:
            raise ImageInspectError("image config does not match its digest")
        return response.json()
