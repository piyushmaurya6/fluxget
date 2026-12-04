"""Adaptive streaming manifest parser (HLS & DASH) with strict non-DRM enforcement."""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import aiohttp

from .models import MediaVariant

# Known DRM system UUIDs and scheme URIs (always rejected; never bypassed)
_DRM_IDENTIFIERS = (
    "edef8ba9-79d6-4ace-a3c8-27dcd51d21ed",  # Widevine
    "9a04f079-9840-4286-ab92-e65be0885f95",  # PlayReady
    "94ce86fb-07ff-4f43-adb8-93d2fa968ca2",  # FairPlay
    "com.apple.streamingkeydelivery",        # FairPlay KEYFORMAT
    "5e629af5-38da-4063-8977-97ffbd9902d4",  # Marlin
    "f239e769-efa3-4850-9c16-a903c6932efb",  # Adobe Access / Primetime
    "e2719d58-a985-b3c9-781a-b030af78d30e",  # W3C ClearKey DRM
    "1077efec-c0b2-4d02-ace3-3c1e52e2fb4b",  # W3C Common PSSH
    "widevine",
    "playready",
    "fairplay",
)

_HLS_DRM_METHODS = {"SAMPLE-AES", "SAMPLE-AES-CTR", "SAMPLE-AES-CENC"}

_HLS_ATTR_RE = re.compile(r'([A-Za-z0-9-]+)=(?:"([^"]*)"|([^,]*))')
_ISO_DUR_RE = re.compile(
    r"^P(?:(\d+)Y)?(?:(\d+)M)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?)?$"
)
_DASH_TMPL_RE = re.compile(r"\$([A-Za-z]+)(?:%0?(\d+)d)?\$")


class DRMProtectedStreamError(Exception):
    """Raised when an HLS or DASH manifest declares DRM protection."""


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _local_attr_name(attr: str) -> str:
    if "}" in attr:
        return attr.split("}", 1)[1]
    if ":" in attr:
        return attr.split(":", 1)[1]
    return attr


def _parse_hls_attrs(raw: str) -> Dict[str, str]:
    attrs: Dict[str, str] = {}
    for m in _HLS_ATTR_RE.finditer(raw):
        key = m.group(1).strip().upper()
        val = m.group(2) if m.group(2) is not None else (m.group(3) or "").strip()
        attrs[key] = val
    return attrs


def _parse_iso_duration(val: str) -> float:
    if not val:
        return 0.0
    m = _ISO_DUR_RE.match(val.strip())
    if not m:
        return 0.0
    days = int(m.group(3) or 0)
    hours = int(m.group(4) or 0)
    minutes = int(m.group(5) or 0)
    seconds = float(m.group(6) or 0.0)
    return days * 86400.0 + hours * 3600.0 + minutes * 60.0 + seconds


def _parse_dash_range(raw: str) -> Optional[Tuple[int, int]]:
    if not raw or "-" not in raw:
        return None
    left, _, right = raw.strip().partition("-")
    if not left or not right:
        return None
    try:
        return int(left), int(right)
    except ValueError:
        return None


def _parse_hls_byterange(raw: str, prev_end: Optional[int] = None) -> Optional[Tuple[int, int]]:
    if not raw:
        return None
    raw = raw.strip()
    if "@" in raw:
        len_part, _, off_part = raw.partition("@")
        try:
            length = int(len_part)
            offset = int(off_part)
            return offset, offset + max(0, length) - 1
        except ValueError:
            return None
    if prev_end is None:
        return None
    try:
        length = int(raw)
        offset = prev_end + 1
        return offset, offset + max(0, length) - 1
    except ValueError:
        return None


def _expand_dash_template(
    template: str,
    rep_id: str,
    bandwidth: int,
    number: int = 0,
    time_val: int = 0,
) -> str:
    sentinel = "\x00"
    escaped = template.replace("$$", sentinel)

    def _repl(match: re.Match[str]) -> str:
        name = match.group(1)
        width_str = match.group(2)
        width = int(width_str) if width_str else 0
        if name == "RepresentationID":
            return str(rep_id)
        if name == "Bandwidth":
            return f"{bandwidth:0{width}d}" if width else str(bandwidth)
        if name == "Number":
            return f"{number:0{width}d}" if width else str(number)
        if name == "Time":
            return f"{time_val:0{width}d}" if width else str(time_val)
        return match.group(0)

    return _DASH_TMPL_RE.sub(_repl, escaped).replace(sentinel, "$")


def _infer_media_kind(mime_type: str, codecs: str, content_type: str = "") -> str:
    ct = content_type.strip().lower()
    if ct in ("video", "audio"):
        return ct
    mt = mime_type.strip().lower()
    if mt.startswith("video/"):
        return "video"
    if mt.startswith("audio/"):
        return "audio"
    c = codecs.strip().lower()
    if any(tok in c for tok in ("avc1", "avc3", "hev1", "hvc1", "vp8", "vp9", "vp09", "av01")):
        return "video"
    if any(tok in c for tok in ("mp4a", "opus", "vorbis", "ac-3", "ec-3", "flac", "dtsc")):
        return "audio"
    return ""


class MediaParser:
    """Parser for non-DRM HLS (.m3u8) and MPEG-DASH (.mpd) manifests."""

    def build_headers(
        self,
        headers: Optional[Dict[str, str]] = None,
        cookies: str = "",
        user_agent: str = "FluxGet/1.0",
        referer: str = "",
    ) -> Dict[str, str]:
        """Build HTTP request headers merging explicit headers, Cookie, Referer, and User-Agent."""
        merged: Dict[str, str] = {}
        lower_keys: Dict[str, str] = {}
        if headers:
            for k, v in headers.items():
                if v is None:
                    continue
                merged[str(k)] = str(v)
                lower_keys[str(k).lower()] = str(k)

        if user_agent and "user-agent" not in lower_keys:
            merged["User-Agent"] = user_agent
        if cookies and "cookie" not in lower_keys:
            merged["Cookie"] = cookies
        if referer and "referer" not in lower_keys:
            merged["Referer"] = referer
        return merged

    async def _fetch_text(
        self,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        cookies: str = "",
        user_agent: str = "FluxGet/1.0",
        referer: str = "",
    ) -> Tuple[str, str]:
        req_headers = self.build_headers(
            headers=headers,
            cookies=cookies,
            user_agent=user_agent,
            referer=referer,
        )
        timeout = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(headers=req_headers, timeout=timeout) as session:
            async with session.get(url, allow_redirects=True) as resp:
                resp.raise_for_status()
                body = await resp.text(encoding="utf-8", errors="replace")
                return str(resp.url), body

    @staticmethod
    def _detect_manifest_type(url: str, body: str) -> str:
        head = body.lstrip()[:1024]
        if "#EXTM3U" in head:
            return "hls"
        if "<MPD" in head or "<mpd" in head.lower():
            return "dash"
        path = urlparse(url).path.lower()
        if path.endswith(".m3u8") or ".m3u8" in path:
            return "hls"
        if path.endswith(".mpd") or ".mpd" in path:
            return "dash"
        raise ValueError(f"Unrecognized streaming manifest format for URL: {url}")

    # ------------------------------------------------------------------
    # Strict Non-DRM Guards
    # ------------------------------------------------------------------

    @staticmethod
    def _check_hls_drm(body: str) -> None:
        for raw_line in body.splitlines():
            line = raw_line.strip()
            if not (line.startswith("#EXT-X-KEY:") or line.startswith("#EXT-X-SESSION-KEY:")):
                continue
            _, _, attr_str = line.partition(":")
            attrs = _parse_hls_attrs(attr_str)
            method = attrs.get("METHOD", "").strip().upper()
            keyformat = attrs.get("KEYFORMAT", "").strip().lower()
            uri = attrs.get("URI", "").strip().lower()

            if method in _HLS_DRM_METHODS:
                raise DRMProtectedStreamError("DRM-protected HLS stream is not supported")
            if uri.startswith("skd://"):
                raise DRMProtectedStreamError("DRM-protected HLS stream is not supported")
            if keyformat and any(drm in keyformat for drm in _DRM_IDENTIFIERS):
                raise DRMProtectedStreamError("DRM-protected HLS stream is not supported")

    @staticmethod
    def _check_dash_drm(root: ET.Element) -> None:
        # Check every element that may contain <ContentProtection> siblings
        for parent in root.iter():
            cp_children = [el for el in list(parent) if _local_tag(el.tag) == "ContentProtection"]
            if not cp_children:
                continue

            has_mp4_prot_kid = False
            has_sister_cp = False
            for cp in cp_children:
                scheme = (cp.attrib.get("schemeIdUri") or "").strip().lower()
                if any(drm in scheme for drm in _DRM_IDENTIFIERS):
                    raise DRMProtectedStreamError("DRM-protected DASH stream is not supported")

                for child in cp:
                    ctag = _local_tag(child.tag).lower()
                    if ctag in ("pssh", "pro"):
                        raise DRMProtectedStreamError("DRM-protected DASH stream is not supported")

                if scheme == "urn:mpeg:dash:mp4protection:2011":
                    has_kid = any(_local_attr_name(k).lower() == "default_kid" for k in cp.attrib)
                    if has_kid:
                        has_mp4_prot_kid = True
                else:
                    has_sister_cp = True

            if has_mp4_prot_kid and has_sister_cp:
                raise DRMProtectedStreamError("DRM-protected DASH stream is not supported")

    # ------------------------------------------------------------------
    # HLS Parsing
    # ------------------------------------------------------------------

    def _parse_hls_master(self, base_url: str, body: str) -> List[MediaVariant]:
        audio_groups: Dict[str, List[Dict[str, str]]] = {}
        lines = [ln.strip() for ln in body.splitlines()]

        for line in lines:
            if not line.startswith("#EXT-X-MEDIA:"):
                continue
            attrs = _parse_hls_attrs(line[len("#EXT-X-MEDIA:") :])
            if attrs.get("TYPE", "").upper() != "AUDIO":
                continue
            group_id = attrs.get("GROUP-ID", "")
            raw_uri = attrs.get("URI", "")
            resolved_uri = urljoin(base_url, raw_uri) if raw_uri else ""
            audio_groups.setdefault(group_id, []).append(
                {
                    "group_id": group_id,
                    "name": attrs.get("NAME", ""),
                    "language": attrs.get("LANGUAGE", ""),
                    "uri": resolved_uri,
                    "default": attrs.get("DEFAULT", "NO").upper(),
                    "autoselect": attrs.get("AUTOSELECT", "NO").upper(),
                }
            )

        def _pick_audio(group_id: str) -> str:
            candidates = [a for a in audio_groups.get(group_id, []) if a.get("uri")]
            if not candidates:
                return ""
            for a in candidates:
                if a["default"] == "YES":
                    return a["uri"]
            for a in candidates:
                if a["autoselect"] == "YES":
                    return a["uri"]
            return candidates[0]["uri"]

        variants: List[MediaVariant] = []
        idx = 0
        i = 0
        while i < len(lines):
            line = lines[i]
            if line.startswith("#EXT-X-STREAM-INF:"):
                attrs = _parse_hls_attrs(line[len("#EXT-X-STREAM-INF:") :])
                uri = ""
                j = i + 1
                while j < len(lines):
                    nxt = lines[j]
                    if nxt and not nxt.startswith("#"):
                        uri = urljoin(base_url, nxt)
                        break
                    if nxt.startswith("#EXT-X-STREAM-INF:"):
                        break
                    j += 1
                i = j
                if not uri:
                    i += 1
                    continue

                bandwidth = 0
                for bw_key in ("BANDWIDTH", "AVERAGE-BANDWIDTH"):
                    if bw_key in attrs:
                        try:
                            bandwidth = int(float(attrs[bw_key]))
                            break
                        except ValueError:
                            pass

                width = 0
                height = 0
                resolution = attrs.get("RESOLUTION", "").strip()
                if "x" in resolution.lower():
                    w_str, _, h_str = resolution.lower().partition("x")
                    try:
                        width = int(w_str)
                        height = int(h_str)
                    except ValueError:
                        width = height = 0

                codecs = attrs.get("CODECS", "")
                frame_rate = attrs.get("FRAME-RATE", "")
                audio_group = attrs.get("AUDIO", "")
                audio_url = _pick_audio(audio_group) if audio_group else ""

                if height > 0:
                    label = f"{height}p"
                    if bandwidth > 0:
                        label = f"{height}p ({bandwidth // 1000} kbps)"
                elif bandwidth > 0:
                    label = f"HLS ({bandwidth // 1000} kbps)"
                else:
                    label = f"HLS Stream {idx + 1}"

                has_video = True
                if width == 0 and height == 0 and codecs and _infer_media_kind("", codecs) == "audio":
                    has_video = False

                variants.append(
                    MediaVariant(
                        id=f"hls-{idx}",
                        stream_type="hls",
                        url=uri,
                        label=label,
                        resolution=f"{width}x{height}" if width and height else resolution,
                        width=width,
                        height=height,
                        bandwidth=bandwidth,
                        codecs=codecs,
                        mime_type="application/vnd.apple.mpegurl",
                        audio_url=audio_url,
                        has_video=has_video,
                        has_audio=True,
                        meta={
                            "variant_url": uri,
                            "audio_url": audio_url,
                            "audio_group": audio_group,
                            "master_url": base_url,
                            "frame_rate": frame_rate,
                        },
                    )
                )
                idx += 1
            i += 1

        variants.sort(key=lambda v: (v.has_video, v.height, v.width, v.bandwidth), reverse=True)
        return variants

    def _parse_hls_media_playlist(
        self, base_url: str, body: str
    ) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]], float, bool]:
        self._check_hls_drm(body)
        lines = [ln.strip() for ln in body.splitlines()]

        init_segment: Optional[Dict[str, Any]] = None
        segments: List[Dict[str, Any]] = []
        total_duration = 0.0
        pending_duration = 0.0
        pending_byterange: Optional[str] = None
        prev_end_by_uri: Dict[str, int] = {}
        current_key: Optional[Dict[str, Any]] = None
        media_sequence = 0

        for line in lines:
            if not line:
                continue
            if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
                try:
                    media_sequence = int(line.split(":", 1)[1].strip())
                except ValueError:
                    pass
                continue
            if line.startswith("#EXT-X-KEY:"):
                attrs = _parse_hls_attrs(line[len("#EXT-X-KEY:") :])
                method = attrs.get("METHOD", "NONE").strip().upper()
                if method == "NONE":
                    current_key = None
                else:
                    key_uri = attrs.get("URI", "")
                    current_key = {
                        "method": method,
                        "uri": urljoin(base_url, key_uri) if key_uri else "",
                        "iv": attrs.get("IV", ""),
                    }
                continue
            if line.startswith("#EXT-X-MAP:"):
                attrs = _parse_hls_attrs(line[len("#EXT-X-MAP:") :])
                map_uri = attrs.get("URI", "")
                if map_uri:
                    resolved_map = urljoin(base_url, map_uri)
                    br = _parse_hls_byterange(attrs.get("BYTERANGE", ""))
                    init_segment = {"url": resolved_map, "byte_range": br}
                continue
            if line.startswith("#EXTINF:"):
                dur_part = line[len("#EXTINF:") :].split(",", 1)[0].strip()
                try:
                    pending_duration = float(dur_part)
                except ValueError:
                    pending_duration = 0.0
                continue
            if line.startswith("#EXT-X-BYTERANGE:"):
                pending_byterange = line[len("#EXT-X-BYTERANGE:") :].strip()
                continue
            if line.startswith("#"):
                continue

            seg_url = urljoin(base_url, line)
            byte_range: Optional[Tuple[int, int]] = None
            if pending_byterange is not None:
                byte_range = _parse_hls_byterange(
                    pending_byterange, prev_end_by_uri.get(seg_url)
                )
                if byte_range is not None:
                    prev_end_by_uri[seg_url] = byte_range[1]
                pending_byterange = None

            seg_idx = len(segments)
            seg_entry: Dict[str, Any] = {
                "index": seg_idx,
                "url": seg_url,
                "byte_range": byte_range,
                "duration": pending_duration,
            }
            if current_key is not None:
                seg_entry["key"] = dict(current_key, sequence=media_sequence + seg_idx)

            segments.append(seg_entry)
            total_duration += pending_duration
            pending_duration = 0.0

        is_fmp4 = init_segment is not None
        if not is_fmp4 and segments:
            first_path = urlparse(segments[0]["url"]).path.lower()
            if first_path.endswith((".m4s", ".mp4", ".m4a", ".cmfv", ".cmfa")):
                is_fmp4 = True

        return init_segment, segments, total_duration, is_fmp4

    # ------------------------------------------------------------------
    # DASH Parsing
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_base_url(parent_base: str, el: ET.Element) -> str:
        for child in el:
            if _local_tag(child.tag) == "BaseURL" and child.text and child.text.strip():
                return urljoin(parent_base, child.text.strip())
        return parent_base

    @staticmethod
    def _find_child(el: ET.Element, tag_name: str) -> Optional[ET.Element]:
        for child in el:
            if _local_tag(child.tag) == tag_name:
                return child
        return None

    @staticmethod
    def _find_children(el: ET.Element, tag_name: str) -> List[ET.Element]:
        return [child for child in el if _local_tag(child.tag) == tag_name]

    def _merge_dash_segment_elements(
        self,
        tag_name: str,
        period_el: ET.Element,
        aset_el: ET.Element,
        rep_el: ET.Element,
    ) -> Tuple[Dict[str, str], Optional[ET.Element]]:
        merged_attrs: Dict[str, str] = {}
        active_el: Optional[ET.Element] = None
        for container in (period_el, aset_el, rep_el):
            found = self._find_child(container, tag_name)
            if found is not None:
                merged_attrs.update(found.attrib)
                active_el = found
        return merged_attrs, active_el

    def _build_dash_rep_segments(
        self,
        rep_id: str,
        bandwidth: int,
        rep_base: str,
        period_duration: float,
        period_el: ET.Element,
        aset_el: ET.Element,
        rep_el: ET.Element,
    ) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]], float]:
        # 1. SegmentTemplate
        tmpl_attrs, tmpl_el = self._merge_dash_segment_elements(
            "SegmentTemplate", period_el, aset_el, rep_el
        )
        if tmpl_el is not None or tmpl_attrs:
            timescale = max(1, int(tmpl_attrs.get("timescale", "1")))
            start_number = int(tmpl_attrs.get("startNumber", "1"))
            init_tmpl = tmpl_attrs.get("initialization", "")
            media_tmpl = tmpl_attrs.get("media", "")

            init_seg: Optional[Dict[str, Any]] = None
            if init_tmpl:
                init_path = _expand_dash_template(init_tmpl, rep_id, bandwidth, number=start_number)
                init_seg = {"url": urljoin(rep_base, init_path), "byte_range": None}

            segments: List[Dict[str, Any]] = []
            total_dur = 0.0

            # Locate SegmentTimeline at rep -> aset -> period
            timeline_el: Optional[ET.Element] = None
            for container in (rep_el, aset_el, period_el):
                st = self._find_child(container, "SegmentTemplate")
                if st is not None:
                    tl = self._find_child(st, "SegmentTimeline")
                    if tl is not None:
                        timeline_el = tl
                        break

            if timeline_el is not None:
                cur_t = 0
                cur_num = start_number
                for s_el in self._find_children(timeline_el, "S"):
                    if "t" in s_el.attrib:
                        cur_t = int(s_el.attrib["t"])
                    d_val = int(s_el.attrib.get("d", "0"))
                    r_val = int(s_el.attrib.get("r", "0"))
                    if d_val <= 0:
                        continue
                    if r_val < 0:
                        if period_duration > 0:
                            rem = max(0.0, period_duration - (cur_t / timescale))
                            repeat_count = max(1, math.ceil(rem / (d_val / timescale)))
                        else:
                            repeat_count = 1
                    else:
                        repeat_count = r_val + 1

                    seg_dur = d_val / timescale
                    for _ in range(repeat_count):
                        seg_path = _expand_dash_template(
                            media_tmpl, rep_id, bandwidth, number=cur_num, time_val=cur_t
                        )
                        segments.append(
                            {
                                "index": len(segments),
                                "url": urljoin(rep_base, seg_path),
                                "byte_range": None,
                                "duration": seg_dur,
                            }
                        )
                        total_dur += seg_dur
                        cur_t += d_val
                        cur_num += 1
            else:
                dur_ticks = int(tmpl_attrs.get("duration", "0"))
                if dur_ticks > 0 and media_tmpl:
                    seg_dur = dur_ticks / timescale
                    count = max(1, math.ceil(period_duration / seg_dur)) if period_duration > 0 else 1
                    for i in range(count):
                        num = start_number + i
                        t_val = i * dur_ticks
                        seg_path = _expand_dash_template(
                            media_tmpl, rep_id, bandwidth, number=num, time_val=t_val
                        )
                        segments.append(
                            {
                                "index": i,
                                "url": urljoin(rep_base, seg_path),
                                "byte_range": None,
                                "duration": seg_dur,
                            }
                        )
                        total_dur += seg_dur
                elif media_tmpl:
                    seg_path = _expand_dash_template(
                        media_tmpl, rep_id, bandwidth, number=start_number, time_val=0
                    )
                    segments.append(
                        {
                            "index": 0,
                            "url": urljoin(rep_base, seg_path),
                            "byte_range": None,
                            "duration": period_duration,
                        }
                    )
                    total_dur = period_duration

            return init_seg, segments, total_dur or period_duration

        # 2. SegmentList
        list_attrs, list_el = self._merge_dash_segment_elements(
            "SegmentList", period_el, aset_el, rep_el
        )
        if list_el is not None:
            timescale = max(1, int(list_attrs.get("timescale", "1")))
            dur_ticks = int(list_attrs.get("duration", "0"))
            seg_dur = (dur_ticks / timescale) if dur_ticks > 0 else 0.0

            init_seg = None
            init_el = self._find_child(list_el, "Initialization")
            if init_el is not None:
                src = init_el.attrib.get("sourceURL", "")
                init_url = urljoin(rep_base, src) if src else rep_base
                init_seg = {
                    "url": init_url,
                    "byte_range": _parse_dash_range(init_el.attrib.get("range", "")),
                }

            segments = []
            for idx, su in enumerate(self._find_children(list_el, "SegmentURL")):
                media_attr = su.attrib.get("media", "")
                seg_url = urljoin(rep_base, media_attr) if media_attr else rep_base
                byte_range = _parse_dash_range(su.attrib.get("mediaRange", ""))
                segments.append(
                    {
                        "index": idx,
                        "url": seg_url,
                        "byte_range": byte_range,
                        "duration": seg_dur,
                    }
                )
            total_dur = (seg_dur * len(segments)) if seg_dur > 0 else period_duration
            return init_seg, segments, total_dur

        # 3. SegmentBase / single BaseURL
        _, base_el = self._merge_dash_segment_elements("SegmentBase", period_el, aset_el, rep_el)
        init_seg = None
        if base_el is not None:
            init_el = self._find_child(base_el, "Initialization")
            if init_el is not None:
                src = init_el.attrib.get("sourceURL", "")
                # If Initialization points to a separate resource, include it;
                # if it is merely a byte range inside the same single BaseURL file,
                # downloading the full BaseURL already includes byte 0..init_end.
                if src:
                    resolved_init = urljoin(rep_base, src)
                    if resolved_init != rep_base:
                        init_seg = {
                            "url": resolved_init,
                            "byte_range": _parse_dash_range(init_el.attrib.get("range", "")),
                        }

        segments = [
            {
                "index": 0,
                "url": rep_base,
                "byte_range": None,
                "duration": period_duration,
            }
        ]
        return init_seg, segments, period_duration

    def _parse_dash_mpd(
        self, final_url: str, body: str
    ) -> Tuple[List[MediaVariant], Dict[str, Any]]:
        root = ET.fromstring(body)
        self._check_dash_drm(root)

        mpd_duration = _parse_iso_duration(root.attrib.get("mediaPresentationDuration", ""))
        mpd_base = self._resolve_base_url(final_url, root)

        periods = self._find_children(root, "Period")
        if not periods:
            return [], {"mpd_duration": mpd_duration, "periods": []}

        # Inspect first period for variant enumeration while keeping full period info
        period_el = periods[0]
        period_dur = _parse_iso_duration(period_el.attrib.get("duration", "")) or mpd_duration
        period_base = self._resolve_base_url(mpd_base, period_el)

        video_reps: List[Dict[str, Any]] = []
        audio_reps: List[Dict[str, Any]] = []

        for aset_idx, aset_el in enumerate(self._find_children(period_el, "AdaptationSet")):
            aset_base = self._resolve_base_url(period_base, aset_el)
            aset_ct = aset_el.attrib.get("contentType", "")
            aset_mime = aset_el.attrib.get("mimeType", "")
            aset_codecs = aset_el.attrib.get("codecs", "")
            aset_lang = aset_el.attrib.get("lang", "")

            reps = self._find_children(aset_el, "Representation")
            inferred_kind = _infer_media_kind(aset_mime, aset_codecs, aset_ct)
            if not inferred_kind:
                for r in reps:
                    inferred_kind = _infer_media_kind(
                        r.attrib.get("mimeType", ""),
                        r.attrib.get("codecs", ""),
                    )
                    if inferred_kind:
                        break

            for rep_idx, rep_el in enumerate(reps):
                rep_id = rep_el.attrib.get("id") or f"{aset_idx}-{rep_idx}"
                rep_base = self._resolve_base_url(aset_base, rep_el)
                mime_type = rep_el.attrib.get("mimeType") or aset_mime
                codecs = rep_el.attrib.get("codecs") or aset_codecs
                kind = _infer_media_kind(mime_type, codecs, aset_ct) or inferred_kind
                bandwidth = int(float(rep_el.attrib.get("bandwidth", "0") or 0))
                width = int(float(rep_el.attrib.get("width", aset_el.attrib.get("width", "0")) or 0))
                height = int(float(rep_el.attrib.get("height", aset_el.attrib.get("height", "0")) or 0))

                init_seg, segments, rep_dur = self._build_dash_rep_segments(
                    rep_id=rep_id,
                    bandwidth=bandwidth,
                    rep_base=rep_base,
                    period_duration=period_dur,
                    period_el=period_el,
                    aset_el=aset_el,
                    rep_el=rep_el,
                )

                entry = {
                    "rep_id": rep_id,
                    "aset_index": aset_idx,
                    "period_index": 0,
                    "base_url": rep_base,
                    "mime_type": mime_type,
                    "codecs": codecs,
                    "lang": aset_lang,
                    "bandwidth": bandwidth,
                    "width": width,
                    "height": height,
                    "init": init_seg,
                    "segments": segments,
                    "duration": rep_dur or period_dur,
                }
                if kind == "audio":
                    audio_reps.append(entry)
                else:
                    video_reps.append(entry)

        best_audio = max(audio_reps, key=lambda r: r["bandwidth"]) if audio_reps else None

        variants: List[MediaVariant] = []
        for idx, vr in enumerate(video_reps):
            dur = vr["duration"] or mpd_duration
            total_bw = vr["bandwidth"] + (best_audio["bandwidth"] if best_audio else 0)
            est_bytes = int((total_bw * dur) / 8) if (dur > 0 and total_bw > 0) else 0
            seg_count = len(vr["segments"]) + (len(best_audio["segments"]) if best_audio else 0)

            h = vr["height"]
            w = vr["width"]
            bw = vr["bandwidth"]
            if h > 0:
                label = f"{h}p ({bw // 1000} kbps)" if bw > 0 else f"{h}p"
            elif bw > 0:
                label = f"DASH Video ({bw // 1000} kbps)"
            else:
                label = f"DASH Video {idx + 1}"

            variants.append(
                MediaVariant(
                    id=f"dash-v-{vr['rep_id']}",
                    stream_type="dash",
                    url=final_url,
                    label=label,
                    resolution=f"{w}x{h}" if w and h else "",
                    width=w,
                    height=h,
                    bandwidth=bw,
                    codecs=vr["codecs"],
                    mime_type=vr["mime_type"] or "application/dash+xml",
                    audio_url=best_audio["base_url"] if best_audio else "",
                    has_video=True,
                    has_audio=bool(best_audio),
                    duration=dur,
                    segment_count=seg_count,
                    estimated_bytes=est_bytes,
                    meta={
                        "mpd_url": final_url,
                        "video_rep_id": vr["rep_id"],
                        "audio_rep_id": best_audio["rep_id"] if best_audio else "",
                        "adaptation_info": {
                            "period_index": vr["period_index"],
                            "video_aset_index": vr["aset_index"],
                            "audio_aset_index": best_audio["aset_index"] if best_audio else None,
                            "video_codecs": vr["codecs"],
                            "video_mime": vr["mime_type"],
                            "audio_codecs": best_audio["codecs"] if best_audio else "",
                            "audio_mime": best_audio["mime_type"] if best_audio else "",
                            "audio_only": False,
                        },
                    },
                )
            )

        if best_audio is not None:
            dur = best_audio["duration"] or mpd_duration
            bw = best_audio["bandwidth"]
            est_bytes = int((bw * dur) / 8) if (dur > 0 and bw > 0) else 0
            variants.append(
                MediaVariant(
                    id=f"dash-a-{best_audio['rep_id']}",
                    stream_type="dash",
                    url=final_url,
                    label=f"Audio Only ({bw // 1000} kbps)" if bw > 0 else "Audio Only",
                    resolution="",
                    width=0,
                    height=0,
                    bandwidth=bw,
                    codecs=best_audio["codecs"],
                    mime_type=best_audio["mime_type"] or "audio/mp4",
                    audio_url=best_audio["base_url"],
                    has_video=False,
                    has_audio=True,
                    duration=dur,
                    segment_count=len(best_audio["segments"]),
                    estimated_bytes=est_bytes,
                    meta={
                        "mpd_url": final_url,
                        "video_rep_id": "",
                        "audio_rep_id": best_audio["rep_id"],
                        "adaptation_info": {
                            "period_index": best_audio["period_index"],
                            "video_aset_index": None,
                            "audio_aset_index": best_audio["aset_index"],
                            "audio_codecs": best_audio["codecs"],
                            "audio_mime": best_audio["mime_type"],
                            "audio_only": True,
                        },
                    },
                )
            )

        variants.sort(key=lambda v: (v.has_video, v.height, v.width, v.bandwidth), reverse=True)
        return variants, {"video_reps": video_reps, "audio_reps": audio_reps, "duration": period_dur or mpd_duration}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def inspect_manifest(
        self,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        cookies: str = "",
        user_agent: str = "FluxGet/1.0",
    ) -> List[MediaVariant]:
        """Fetch and inspect an HLS or DASH manifest, enforcing strict non-DRM checks."""
        final_url, body = await self._fetch_text(
            url, headers=headers, cookies=cookies, user_agent=user_agent
        )
        kind = self._detect_manifest_type(final_url, body)

        if kind == "hls":
            self._check_hls_drm(body)
            if "#EXT-X-STREAM-INF:" in body:
                return self._parse_hls_master(final_url, body)
            init_seg, segments, duration, _ = self._parse_hls_media_playlist(final_url, body)
            return [
                MediaVariant(
                    id="hls-0",
                    stream_type="hls",
                    url=final_url,
                    label="HLS Stream",
                    mime_type="application/vnd.apple.mpegurl",
                    has_video=True,
                    has_audio=True,
                    duration=duration,
                    segment_count=len(segments),
                    meta={
                        "variant_url": final_url,
                        "audio_url": "",
                        "has_init": init_seg is not None,
                    },
                )
            ]

        variants, _ = self._parse_dash_mpd(final_url, body)
        return variants

    async def resolve_stream_plan(
        self,
        url: str,
        stream_type: str,
        variant_meta: Dict[str, Any],
        headers: Optional[Dict[str, str]] = None,
        cookies: str = "",
        user_agent: str = "FluxGet/1.0",
    ) -> Dict[str, Any]:
        """Resolve exact initialization and segment download plan for a selected variant."""
        stype = (stream_type or "").lower()

        if stype == "hls":
            variant_url = str(variant_meta.get("variant_url") or url)
            audio_url = str(variant_meta.get("audio_url") or "")

            final_v_url, v_body = await self._fetch_text(
                variant_url, headers=headers, cookies=cookies, user_agent=user_agent
            )
            self._check_hls_drm(v_body)

            if "#EXT-X-STREAM-INF:" in v_body:
                master_variants = self._parse_hls_master(final_v_url, v_body)
                if not master_variants:
                    raise ValueError("HLS master playlist contains no stream variants")
                best = master_variants[0]
                variant_url = best.meta.get("variant_url", best.url)
                if not audio_url:
                    audio_url = best.meta.get("audio_url", "")
                final_v_url, v_body = await self._fetch_text(
                    variant_url, headers=headers, cookies=cookies, user_agent=user_agent
                )
                self._check_hls_drm(v_body)

            video_init, video_segments, v_dur, v_fmp4 = self._parse_hls_media_playlist(
                final_v_url, v_body
            )

            audio_init: Optional[Dict[str, Any]] = None
            audio_segments: List[Dict[str, Any]] = []
            a_dur = 0.0
            a_fmp4 = False
            if audio_url:
                final_a_url, a_body = await self._fetch_text(
                    audio_url, headers=headers, cookies=cookies, user_agent=user_agent
                )
                self._check_hls_drm(a_body)
                audio_init, audio_segments, a_dur, a_fmp4 = self._parse_hls_media_playlist(
                    final_a_url, a_body
                )

            return {
                "stream_type": "hls",
                "is_fmp4": bool(v_fmp4 or a_fmp4 or video_init or audio_init),
                "duration": float(v_dur or a_dur),
                "video_init": video_init,
                "audio_init": audio_init,
                "video_segments": video_segments,
                "audio_segments": audio_segments,
            }

        if stype == "dash":
            mpd_url = str(variant_meta.get("mpd_url") or url)
            final_mpd_url, mpd_body = await self._fetch_text(
                mpd_url, headers=headers, cookies=cookies, user_agent=user_agent
            )
            _, parsed = self._parse_dash_mpd(final_mpd_url, mpd_body)
            video_reps: List[Dict[str, Any]] = parsed["video_reps"]
            audio_reps: List[Dict[str, Any]] = parsed["audio_reps"]
            adapt_info = variant_meta.get("adaptation_info") or {}
            audio_only = bool(adapt_info.get("audio_only", False))

            video_rep_id = str(variant_meta.get("video_rep_id") or "")
            audio_rep_id = str(variant_meta.get("audio_rep_id") or "")

            chosen_v: Optional[Dict[str, Any]] = None
            if not audio_only:
                if video_rep_id:
                    for vr in video_reps:
                        if vr["rep_id"] == video_rep_id:
                            chosen_v = vr
                            break
                if chosen_v is None and video_reps:
                    chosen_v = max(video_reps, key=lambda r: (r["height"], r["bandwidth"]))

            chosen_a: Optional[Dict[str, Any]] = None
            if audio_rep_id:
                for ar in audio_reps:
                    if ar["rep_id"] == audio_rep_id:
                        chosen_a = ar
                        break
            elif audio_reps and (chosen_v is not None or audio_only):
                chosen_a = max(audio_reps, key=lambda r: r["bandwidth"])

            video_init = chosen_v["init"] if chosen_v else None
            video_segments = chosen_v["segments"] if chosen_v else []
            audio_init = chosen_a["init"] if chosen_a else None
            audio_segments = chosen_a["segments"] if chosen_a else []

            v_mime = (chosen_v["mime_type"] if chosen_v else "").lower()
            is_fmp4 = not (v_mime == "video/mp2t" and video_init is None and audio_init is None)
            duration = float(
                (chosen_v["duration"] if chosen_v else 0.0)
                or (chosen_a["duration"] if chosen_a else 0.0)
                or parsed.get("duration", 0.0)
            )

            return {
                "stream_type": "dash",
                "is_fmp4": is_fmp4,
                "duration": duration,
                "video_init": video_init,
                "audio_init": audio_init,
                "video_segments": video_segments,
                "audio_segments": audio_segments,
            }

        raise ValueError(f"Unsupported stream_type for resolve_stream_plan: {stream_type}")
