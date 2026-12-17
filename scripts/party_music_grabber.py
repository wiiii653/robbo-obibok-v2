#!/usr/bin/env python3
"""Party Music Grabber — comiesieczny zbieracz muzyki z party demoscenowych.

Zrodlo: Demozoo API (primary). Pouet pozostaje fallbackiem na przyszlosc —
API Poueta nie wystawia wygodnie wynikow party (stan na 2026-08).

Plan dzialania:
  1. Pobierz liste party z okna czasowego (domyslnie 45 dni wstecz).
  2. Dla kazdego party pobierz szczegoly (kompetitions) i wybierz muzyczne.
  3. Z kazdego compo wez top-N wynikow (placement 1..N).
  4. Dla kazdej produkcji pobierz szczegoly (platformy + download_links).
  5. Pobierz pliki (scene.org /view/ -> /get/, archiwa, bezposrednie linki).
  6. Rozpakuj archiwa, sklasyfikuj po platformie/rozszerzeniu, wrzuc do
     archiwum/party/<platform>/ (dedupe po nazwie+rozmiarze, atomic writes).
  7. Przebuduj party_cache_local.json (format: {path, name, size}).

Uzycie:
  python party_music_grabber.py --dry-run             # odkrycie + plan
  python party_music_grabber.py                       # pelny przebieg
  python party_music_grabber.py --window-days 60 --top 3
  python party_music_grabber.py --no-cache-rebuild    # bez przebudowy cache

Exit code: 0 = OK (nawet gdy nic nowego), 1 = blad krytyczny.
"""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

from index_config import is_track_file, load_archive_root

# Demozoo stoi za Cloudflarem, ktory od niedawna challenge'uje UA skryptowe: curl/*, Python-urllib/*
# i ciag Mozilla/5.0 dostaja HTTP 403 "Just a moment...", a zwykly zadeklarowany bot-UA przechodzi
# (pomiar 2026-10-26: robbo-grabber/1.0 -> 200 JSON, curl/8.5.0 -> 403, brak UA -> 403).
DEMOZOO_UA = "robbo-grabber/1.0 (+https://github.com/wiiii653/robbo-obibok-v2)"
DEMOZOO_API = "https://demozoo.org/api/v1"
SCENE_ORG = "files.scene.org"
MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 5000  # HVSC monthly updates carry ~650+ members (2026-08)
MAX_ARCHIVE_UNPACKED_BYTES = 2 * 1024 * 1024 * 1024
MAX_REDIRECTS = 5

# Zaufane serwery plikow demosceny, ktore nie maja HTTPS (grabber pobiera z
# nich od poczatku; walidacja URL-i ma blokowac SSRF, nie lamac dzialajacych
# zrodel). scene.org traktujemy osobno przez _is_scene_org (prefix match).
TRUSTED_HTTP_HOSTS = {
    "sndh.atari.org",
    "events.retroscene.org",
    "files.dhs.nu",
    "no-fragments.atari.org",
    "dma-sc.atari.org",
    "csdb.dk",
    "ftp.pigwa.net",
    "iki.fi",
    "juicycube.net",
    "theparty.dk",
    "blog.argasinski.eu",
    "wavetable.cymru",
    "www.razor1911.com",
}

# Natywne formaty platform, ktore Robbo umie zagrac (kolekcje + GME console
# plugin). BEZ nagran (mp3/wav/ogg) — tylko wlasciwe formaty maszyn:
#   sid (C64), sap (Atari 8-bit), ay (ZX), ym (Atari ST), nsf (NES),
#   vgm/vgz (Mega Drive), mod/xm/it/s3m/med/dmf (trackery Amiga/PC).
# monitor.py: CONSOLE_EXTENSIONS = {nsf, sap, vgm, vgz, sid, ay, ym} — dla
# tych formatow timeout jest wall-clockowy; trackery (mod/xm/it/s3m) wykrywaja
# koniec przez output-length drop.
ACCEPTED_EXTS = {
    "sid",
    "sap",
    "ay",
    "ym",
    "mod",
    "xm",
    "it",
    "s3m",
    "med",
    "dmf",
    "nsf",
    "vgm",
    "vgz",
    "snd",
    "sndh",
}

# Katalog docelowy wg platformy z Demozoo (nazwa -> katalog, case-insensitive).
PLATFORM_DIR = {
    "Commodore 64": "c64",
    "Atari 8-bit": "atari8",
    "Atari 2600": "atari2600",
    "ZX Spectrum": "zx",
    "Atari ST": "atarist",
    "Amiga": "amiga",
    "Amiga (OCS/ECS)": "amiga",
    "Amiga AGA": "amiga",
    "PC": "pc",
    "MS-DOS": "pc",
    "MS-Dos": "pc",
    "Windows": "pc",
    "Linux": "pc",
    "Nintendo Entertainment System (NES)": "nes",
    "NES": "nes",
    "Mega Drive": "megadrive",
    "Sega Mega Drive": "megadrive",
    "Amstrad CPC": "amstrad_cpc",
}

# Fallback po rozszerzeniu, gdy platforma nieznana.
EXT_DIR = {
    "sid": "c64",
    "sap": "atari8",
    "snd": "atarist",
    "sndh": "atarist",
    "ay": "zx",
    "ym": "atarist",
    "nsf": "nes",
    "vgm": "megadrive",
    "vgz": "megadrive",
    "mod": "amiga",
    "med": "amiga",
    "okt": "amiga",
    "xm": "pc",
    "it": "pc",
    "s3m": "pc",
    "dmf": "pc",
}

# Archiwa do rozpakowania.
ARCHIVE_EXTS = {".zip", ".rar", ".7z", ".lha", ".lzh", ".tar", ".gz", ".tgz", ".tar.gz"}

# Compa muzyczne: nazwa compo pasuje do tych wzorcow (lowercase).
MUSIC_COMPO_RE = re.compile(
    r"music|chiptune|chip.?tunes|tracked|tracker|symphony|fast.?music|listening|dance.?music"
)

SLEEP_BETWEEN = 0.4  # sekundy miedzy zadaniami API (rate limit)


# ---------------------------------------------------------------- HTTP ---


def _get_json(url: str, retries: int = 6) -> dict | None:
    """GET z retry/backoff. Zwraca dict lub None po wyczerpaniu prob."""
    for attempt in range(retries):
        try:
            headers = {"User-Agent": DEMOZOO_UA}
            api_key = os.getenv("DEMOZOO_API_KEY", "")
            if api_key:
                # DemoZoo wymaga klucza od 1.11.2026 (news/539)
                headers["Authorization"] = f"Api-Key {api_key}"
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=40) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            if exc.code in (429, 500, 502, 503, 504):
                time.sleep(3 + attempt * 3)
                continue
            print(f"  [http {exc.code}] {url}", file=sys.stderr)
            return None
        except Exception as exc:
            time.sleep(2 + attempt * 2)
            if attempt == retries - 1:
                print(f"  [err] {url}: {exc}", file=sys.stderr)
    return None


# AppleDouble (._*) — pliki metadanych macOS; magic 00 05 16 07 na początku.
def is_apple_double(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            return f.read(4) == b"\x00\x05\x16\x07"
    except OSError:
        return False


def _is_scene_org(host: str) -> bool:
    return host == "scene.org" or host.endswith(".scene.org")


def _is_trusted_http_host(host: str) -> bool:
    return _is_scene_org(host) or host in TRUSTED_HTTP_HOSTS


def _validate_download_url(url: str) -> None:
    """Reject non-public download URLs before urllib opens a connection."""
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname
    if not host or parsed.username or parsed.password:
        raise ValueError("URL without a valid host")
    scheme = parsed.scheme.lower()
    if scheme != "https" and not (scheme == "http" and _is_trusted_http_host(host.lower())):
        raise ValueError("only HTTPS URLs are allowed (HTTP only for trusted hosts)")
    try:
        port = parsed.port or (443 if scheme == "https" else 80)
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"cannot resolve host {host}") from exc
    if not addresses:
        raise ValueError(f"cannot resolve host {host}")
    for _family, _type, _proto, _canonname, sockaddr in addresses:
        if not ipaddress.ip_address(sockaddr[0]).is_global:
            raise ValueError(f"non-public host {host}")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Return redirects to the caller so every hop is checked before opening."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open_checked_url(url: str, timeout: int):
    """Open a URL after validating every redirect target (maximum five hops)."""
    opener = urllib.request.build_opener(_NoRedirectHandler())
    current_url = url
    for redirect in range(MAX_REDIRECTS + 1):
        _validate_download_url(current_url)
        req = urllib.request.Request(current_url, headers={"User-Agent": DEMOZOO_UA})
        try:
            return opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if exc.code not in {301, 302, 303, 307, 308}:
                raise
            location = exc.headers.get("Location")
            if not location:
                raise IOError("redirect without Location header") from exc
            exc.close()
            if redirect == MAX_REDIRECTS:
                raise IOError(f"too many redirects (>{MAX_REDIRECTS})")
            current_url = urllib.parse.urljoin(current_url, location)
    raise AssertionError("unreachable")


def _download(url: str, dest: Path, retries: int = 3) -> bool:
    """Pobierz plik do dest (atomic). Zwraca True gdy OK."""
    # modlandowe URL bywaja z surowymi spacjami — urllib ich nie znosi
    url = _quote_url(url)
    for attempt in range(retries):
        tmp: str | None = None
        try:
            with _open_checked_url(url, timeout=90) as resp:
                content_length = resp.headers.get("Content-Length")
                if content_length and int(content_length) > MAX_DOWNLOAD_BYTES:
                    raise IOError("response exceeds 200 MB limit")
                dest.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp = tempfile.mkstemp(dir=str(dest.parent), suffix=".part")
                size = 0
                with os.fdopen(fd, "wb") as fh:
                    while chunk := resp.read(1024 * 1024):
                        size += len(chunk)
                        if size > MAX_DOWNLOAD_BYTES:
                            raise IOError("response exceeds 200 MB limit")
                        fh.write(chunk)
            if not size:
                raise IOError("empty response")
            os.replace(tmp, dest)
            tmp = None
            return True
        except Exception as exc:
            if attempt == retries - 1:
                print(f"    ✗ download failed: {exc}")
            time.sleep(2 * (attempt + 1))
        finally:
            if tmp:
                Path(tmp).unlink(missing_ok=True)
    return False


def _quote_url(url: str) -> str:
    """Zakoduj spacje (i inne niebezpieczne znaki) w sciezce URL."""
    try:
        parsed = urllib.parse.urlsplit(url)
        path = urllib.parse.quote(parsed.path, safe="/%:@")
        return urllib.parse.urlunsplit(parsed._replace(path=path))
    except ValueError:
        return url


# ------------------------------------------------------------- Demozoo ---


PARTY_LIST_CACHE = Path(__file__).resolve().parent.parent / "var" / "party_list_cache.json"
LIST_CACHE_HOURS = 200
MAX_LIST_PAGES = 120


def _load_party_list_cache(force: bool = False) -> list[dict] | None:
    try:
        raw = json.loads(PARTY_LIST_CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    age_h = (time.time() - float(raw.get("fetched_at", 0))) / 3600
    # force=True: czytaj mimo wieku — potrzebne, gdy API DemoZoo padlo (403),
    # a stary cache listy wciąż ma daty partii z okna.
    if age_h > LIST_CACHE_HOURS and not force:
        return None
    parties = raw.get("parties")
    if not isinstance(parties, list) or not parties:
        return None
    print(f"  [lista] {len(parties)} party z cache ({age_h:.1f} h)", file=sys.stderr)
    return [p for p in parties if isinstance(p, dict)]


def _save_party_list_cache(parties: list[dict]) -> None:
    try:
        PARTY_LIST_CACHE.parent.mkdir(parents=True, exist_ok=True)
        tmp = PARTY_LIST_CACHE.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"fetched_at": time.time(), "parties": parties}), encoding="utf-8"
        )
        tmp.replace(PARTY_LIST_CACHE)
    except OSError as exc:
        print(f"  [lista] nie zapisano cache: {exc}", file=sys.stderr)


def fetch_all_parties(cutoff_iso: str, refresh: bool = False) -> list[dict]:
    """Paginate po wszystkich party, zwroc te z cutoff <= end_date <= dzisiaj.

    API Demozoo nie filtruje po dacie (parametry sa ignorowane, count zawsze 5563),
    a lista jest sortowana ALFABETYCZNIE — wiec kazdy przebieg musi przejsc wszystkie
    ~56 stron. Dlatego trzymamy cache listy (PARTY_LIST_CACHE, domyslnie 12 h) i twardy
    limit stron: przebieg potrafil zawiesic sie na jednej stronie bez konca
    (zmierzone 2026-10-26: log zamarl na stronie 40 na 7 minut przy zdrowym API).
    Niepielna lista NIE nadpisuje cache i krzyczy o tym na stderr.
    """
    parties: list[dict] = []
    cached = None if refresh else _load_party_list_cache()
    if cached:
        parties = cached
    else:
        page = 1
        complete = False
        while page <= MAX_LIST_PAGES:
            url = f"{DEMOZOO_API}/parties/?format=json&page_size=100&page={page}"
            d = _get_json(url)
            if not d:
                break
            if not isinstance(d, dict):
                print("  [err] invalid party list response", file=sys.stderr)
                break
            results = d.get("results", [])
            if not isinstance(results, list):
                print("  [err] invalid party list results", file=sys.stderr)
                break
            parties.extend(p for p in results if isinstance(p, dict))
            if not d.get("next"):
                complete = True
                break
            page += 1
            if page % 10 == 0:
                print(f"  ...strona {page}", file=sys.stderr)
            time.sleep(SLEEP_BETWEEN)
        if not complete:
            print(
                f"  [lista] NIEKOMPLETNA — przerwano na stronie {min(page, MAX_LIST_PAGES)}"
                f"/{MAX_LIST_PAGES}; cache nietkniety, brakujace party moga zostac pominięte",
                file=sys.stderr,
            )
        elif parties:
            _save_party_list_cache(parties)
        if not parties:
            stale = _load_party_list_cache(force=True)
            if stale:
                print(
                    "  [lista] API DemoZoo nieosiagalne — pracuje na STARYM cache listy",
                    file=sys.stderr,
                )
                parties = stale
    today_iso = time.strftime("%Y-%m-%d")
    return [
        p
        for p in parties
        if isinstance(p.get("end_date"), str) and cutoff_iso <= p["end_date"][:10] <= today_iso
    ]


def fetch_party_detail(party_id: int) -> dict | None:
    return _get_json(f"{DEMOZOO_API}/parties/{party_id}/?format=json")


def fetch_prod_detail(prod_id: int) -> dict | None:
    return _get_json(f"{DEMOZOO_API}/productions/{prod_id}/?format=json")


def is_music_compo(name: str) -> bool:
    return bool(MUSIC_COMPO_RE.search((name or "").lower()))


def get_music_placements(party_detail: dict, top: int) -> list[tuple[str, int, dict]]:
    """Zwroc [(compo_name, placement, production_ref)] dla compo muzycznych."""
    out: list[tuple[str, int, dict]] = []
    competitions = party_detail.get("competitions", [])
    if not isinstance(competitions, list):
        return out
    for compo in competitions:
        if not isinstance(compo, dict):
            continue
        name = compo.get("name", "")
        if not isinstance(name, str):
            continue
        if not is_music_compo(name):
            continue
        results = compo.get("results", [])
        if not isinstance(results, list):
            continue
        for placement, res in enumerate(results[:top], start=1):
            if not isinstance(res, dict):
                continue
            prod = res.get("production") or {}
            if isinstance(prod, dict) and isinstance(prod.get("id"), int):
                out.append((name, placement, prod))
    return out


# --------------------------------------------------------- Klasyfikacja ---


def sanitize(name: str, max_len: int = 80) -> str:
    """Bezpieczna nazwa pliku: litery/cyfry/spacje/myślniki, przycieta."""
    s = re.sub(r"[^\w\s\-\.]+", "", name, flags=re.UNICODE).strip().strip(".")
    s = re.sub(r"\s+", " ", s)
    return s[:max_len] or "untitled"


def platform_dir(platforms: list[str]) -> str | None:
    if platforms:
        lowered = {p.lower(): p for p in platforms if isinstance(p, str)}
        for key, d in PLATFORM_DIR.items():
            if key.lower() in lowered:
                return d
        # nieznana platforma -> zsanitizowana nazwa jako katalog
        return sanitize(platforms[0], 24).lower().replace(" ", "_") or None
    return None


def classify(prod: dict, filename: str) -> tuple[str, str] | None:
    """Zwroc (podkatalog, docelowa_nazwa) albo None (plik niegrywalny)."""
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext not in ACCEPTED_EXTS:
        return None
    raw_platforms = prod.get("platforms", [])
    platforms = (
        [
            p.get("name")
            for p in raw_platforms
            if isinstance(p, dict) and isinstance(p.get("name"), str)
        ]
        if isinstance(raw_platforms, list)
        else []
    )
    sub = platform_dir(platforms)
    if not sub:
        sub = EXT_DIR.get(ext, "other")
    title = sanitize(prod.get("title") or Path(filename).stem)
    return sub, f"{title}.{ext}"


# ------------------------------------------------------------- Archiwa ---


def _is_safe_archive_member(name: str) -> bool:
    parts = name.replace("\\", "/").split("/")
    return bool(name) and not name.startswith(("/", "\\")) and ".." not in parts


def _validate_archive_members(members: list[tuple[str, int]]) -> bool:
    if len(members) > MAX_ARCHIVE_MEMBERS:
        print(f"    ! archiwum ma za dużo plików ({len(members)} > {MAX_ARCHIVE_MEMBERS})")
        return False
    total_size = sum(size for _name, size in members)
    if total_size > MAX_ARCHIVE_UNPACKED_BYTES:
        print("    ! archiwum przekracza limit 2 GB po rozpakowaniu")
        return False
    if any(size < 0 or not _is_safe_archive_member(name) for name, size in members):
        print("    ! archiwum zawiera podejrzaną ścieżkę")
        return False
    return True


def _list_7z_members(path: Path) -> list[tuple[str, int]] | None:
    """Return regular member names and unpacked sizes reported by 7z."""
    try:
        res = subprocess.run(
            ["7z", "l", "-slt", str(path)], capture_output=True, text=True, timeout=60, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"    ! nie można sprawdzić archiwum: {exc}")
        return None
    if res.returncode:
        return None
    members: list[tuple[str, int]] = []
    for block in res.stdout.split("\n\n"):
        values = dict(line.split(" = ", 1) for line in block.splitlines() if " = " in line)
        attributes = values.get("Attributes", "")
        if not attributes.startswith("D") and "Path" in values and "Size" in values:
            try:
                members.append((values["Path"], int(values["Size"])))
            except ValueError:
                return None
    return members


def unpack_archive(path: Path, dest_dir: Path) -> bool:
    """Rozpakuj zip/tar/7z/rar/lha do dest_dir. True gdy cos wyciagnieto."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    low = path.name.lower()
    try:
        if low.endswith(".zip"):
            with zipfile.ZipFile(path) as z:
                members = [
                    (info.filename, info.file_size) for info in z.infolist() if not info.is_dir()
                ]
                if not _validate_archive_members(members):
                    return False
                z.extractall(dest_dir)
            return True
        if (
            low.endswith(".tar")
            or low.endswith(".tgz")
            or low.endswith(".tar.gz")
            or low.endswith(".gz")
        ):
            with tarfile.open(path) as t:
                members = [
                    (member.name, member.size) for member in t.getmembers() if member.isfile()
                ]
                if not _validate_archive_members(members):
                    return False
                t.extractall(dest_dir, filter="data")
            return True
        # 7z / rar / lha / lzh przez binarke 7z (bezpieczny sandbox: -o dest)
        if low.endswith((".7z", ".rar", ".lha", ".lzh")):
            members = _list_7z_members(path)
            if members is None or not _validate_archive_members(members):
                return False
            res = subprocess.run(
                ["7z", "x", "-y", f"-o{dest_dir}", str(path)],
                capture_output=True,
                timeout=180,
            )
            return res.returncode == 0
    except Exception as exc:
        print(f"    ! rozpakowanie nieudane: {exc}")
    return False


# ---------------------------------------------------------------- Run ---


def _same_bytes(candidate: Path, source: Path) -> bool:
    """Czy kandydat ma identyczna zawartosc jak source (po rozmiarze juz wiemy, ze tak)."""
    try:
        return (
            hashlib.sha256(candidate.read_bytes()).digest()
            == hashlib.sha256(source.read_bytes()).digest()
        )
    except OSError:
        # Nie umiemy sprawdzic — lepiej uznac za duplikat niz mnozyc kopie tej samej muzyki.
        return True


def dedupe_path(dest: Path, size: int, source: Path | None = None) -> Path:
    """Znajdz miejsce docelowe dla pliku; ``Path()`` = identyczna kopia juz istnieje.

    Wczesniej rozmiar sprawdzano TYLKO dla nazwy bazowej, a ``(2)``, ``(3)``...
    brane byly w ciemno — wiec przy dwoch roznych utworach o tej samej wielkosci
    (np. 'Keep Running.it' i inny 'Keep Running') kazdy przebieg dokladal kolejna
    kopie: (2), (3), (4), (5) po 9,4 MB (zmierzone 2026-10-26, 36 MB smieci).
    Teraz skanujemy wszystkie kandydaty i porownujemy zawartosc (sha256), a nie
    sam rozmiar.
    """
    candidates = [dest] + [dest.with_name(f"{dest.stem} ({i}){dest.suffix}") for i in range(2, 100)]
    for cand in candidates:
        if cand.exists() and cand.stat().st_size == size:
            if source is None or _same_bytes(cand, source):
                return Path()  # marker: duplikat
    for cand in candidates:
        if not cand.exists():
            return cand
    return Path()


def copy_deduped(source: Path, dest: Path) -> Path:
    """Copy without overwriting a concurrent grabber's file."""
    size = source.stat().st_size
    dest.parent.mkdir(parents=True, exist_ok=True)
    for _attempt in range(100):
        target = dedupe_path(dest, size, source)
        if target == Path():
            return target
        fd, tmp = tempfile.mkstemp(dir=str(target.parent), suffix=".part")
        os.close(fd)
        try:
            shutil.copy2(source, tmp)
            try:
                os.link(tmp, target)
            except FileExistsError:
                continue
            return target
        finally:
            Path(tmp).unlink(missing_ok=True)
    return Path()


TEMP_BASE = Path(__file__).resolve().parent.parent / "var" / "tmp"


def _safe_tempdir() -> tempfile.TemporaryDirectory:
    """Katalog tymczasowy, ktorego sciezka nie ma komponentu zaczynajacego sie od kropki.

    ``is_junk_path()`` (index_config) odrzuca KAZDA sciezke z takim komponentem — a ``TMPDIR``
    bywa ustawiony na cos w rodzaju ``~/.hermes/cache/scratch``. Wtedy kazdy rozpakowany plik
    wyglada jak smiec i produkcja konczy sie cicho ``(0, 0, 0)`` bez zadnego bledu
    (pomiar 2026-10-26: 21 plikow w planie, 0 zapisanych, cache dalej 75 trackow).
    Dlatego trzymamy archiwa tymczasowe w ``var/tmp`` repo — sciezka bez kropek, ten sam dysk
    co cel (szybkie kopiowanie). Fallback na domyslny TMPDIR, gdyby zapis nie wyszedl.
    """
    try:
        TEMP_BASE.mkdir(parents=True, exist_ok=True)
        return tempfile.TemporaryDirectory(prefix="party_", dir=str(TEMP_BASE))
    except OSError:
        return tempfile.TemporaryDirectory(prefix="party_")


def process_production(
    prod: dict,
    compo: str,
    placement: int,
    party_name: str,
    party_root: Path,
    dry: bool,
    *,
    legacy: bool = False,
) -> tuple[int, int, int]:
    """Pobiera/planuje pliki produkcji. Zwraca (pobrane, pominiete, duplikaty)."""
    base = party_root / "legacy" if legacy else party_root
    prefix = "legacy/" if legacy else ""
    links = prod.get("download_links", []) if isinstance(prod, dict) else []
    if not isinstance(links, list) or not links:
        title = prod.get("title") if isinstance(prod, dict) else None
        print(f"    {placement}. {title!r} — brak linków (pomijam)")
        return 0, 1, 0
    ok = skip = dupes = 0
    for link in links:
        try:
            if not isinstance(link, dict):
                raise ValueError("nieprawidłowy wpis linku")
            url = link.get("url", "").strip()
            if not url:
                continue
            # scene.org /view/ -> /get/ (bezposredni download)
            if SCENE_ORG in url and "/view/" in url:
                url = url.replace("/view/", "/get/", 1)
            parsed = urllib.parse.urlparse(url)
            path = parsed.path
            fname = Path(path).name or "download.bin"
            # scene.org download.php?file=... — wyciagnij prawdziwy plik z query
            if fname.lower() == "download.php" and parsed.query:
                q = urllib.parse.parse_qs(parsed.query)
                if q.get("file"):
                    fname = Path(q["file"][0]).name or fname
                    url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}?{urllib.parse.urlencode({'file': q['file'][0]})}"
            ext = Path(fname).suffix.lower().lstrip(".")
            if ext not in ACCEPTED_EXTS and f".{ext}" not in ARCHIVE_EXTS:
                print(f"      ~ {fname} — nie-muzyczny (pomijam link)")
                continue
            _validate_download_url(_quote_url(url))
            if dry:
                print(f"      [plan] {url}")
                ok += 1
                continue
            # pobierz do tymczasowego katalogu
            with _safe_tempdir() as tmp:
                tmp_dir = Path(tmp)
                raw = tmp_dir / fname
                print(f"      ↓ {fname} ({url})")
                if not _download(url, raw):
                    skip += 1
                    continue
                candidates: list[Path] = [raw] if ext in ACCEPTED_EXTS else []
                if f".{ext}" in ARCHIVE_EXTS:
                    extract_dir = tmp_dir / "x"
                    if unpack_archive(raw, extract_dir):
                        for root, _dirs, files in os.walk(extract_dir):
                            for f in files:
                                candidate = Path(root) / f
                                if is_track_file(candidate, ACCEPTED_EXTS):
                                    candidates.append(candidate)
                    else:
                        print("      ! archiwum nierozpakowane")
                for cand in candidates:
                    if not is_track_file(cand, ACCEPTED_EXTS) or is_apple_double(cand):
                        print(f"      ~ {cand.name} — niegrywalny lub AppleDouble (pomijam)")
                        continue
                    cls = classify(prod, cand.name)
                    if not cls:
                        continue
                    sub, fname_out = cls
                    target = copy_deduped(cand, base / sub / fname_out)
                    if target == Path():
                        print(f"      = {prefix}{sub}/{fname_out} (duplikat)")
                        dupes += 1
                        continue
                    print(f"      ✓ {prefix}{sub}/{target.name}")
                    ok += 1
        except Exception as exc:
            print(f"      ! link pominięty: {exc}")
            skip += 1
            continue
    return ok, skip, dupes


def rebuild_cache(party_root: Path, cache_path: Path) -> None:
    entries: list[dict] = []
    for root, _dirs, files in os.walk(party_root):
        for f in sorted(files):
            full = Path(root) / f
            if is_track_file(full, ACCEPTED_EXTS):
                rel = str(full.relative_to(party_root.parent))
                entries.append({"path": rel, "name": Path(f).stem, "size": os.path.getsize(full)})
    cache = {"version": 1, "total": len(entries), "tracks": entries}
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(cache_path.parent), prefix=f".{cache_path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(cache, indent=2, ensure_ascii=False) + "\n")
        os.replace(tmp, cache_path)
    finally:
        Path(tmp).unlink(missing_ok=True)
    print(f"[cache] {len(entries)} tracków -> {cache_path.name}")


def _load_retry(path: Path) -> dict[int, int]:
    """Wczytaj rejestr party do ponowienia {party_id: liczba_probow}."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {int(k): int(v) for k, v in data.items() if str(k).isdigit() and str(v).isdigit()}


def _save_retry(path: Path, retry: dict[int, int]) -> None:
    """Zapisz rejestr ponowień atomowo (mkstemp + os.replace)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".part")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(dict(sorted(retry.items())), fh, indent=2)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _prod_has_links(prod_dict: dict) -> bool:
    """Czy produkcja ma cokolwiek w download_links (czyli jest realny plik)."""
    links = prod_dict.get("download_links", [])
    return isinstance(links, list) and any(
        isinstance(link, dict) and isinstance(link.get("url"), str) and link["url"].strip()
        for link in links
    )


def main() -> int:
    ap = argparse.ArgumentParser(description="Party Music Grabber (Demozoo -> Robbo archive).")
    ap.add_argument(
        "--window-days", type=int, default=45, help="okno czasowe w dniach (domyslnie 45)"
    )
    ap.add_argument(
        "--refresh-list",
        action="store_true",
        help="wymus ponowne sciagniecie listy party (domyslnie cache 12 h)",
    )
    ap.add_argument("--top", type=int, default=5, help="ile top wynikow z compo (domyslnie 5)")
    ap.add_argument("--dry-run", action="store_true", help="tylko odkryj i pokaz plan")
    ap.add_argument(
        "--no-cache-rebuild", action="store_true", help="nie przebudowuj cache na koncu"
    )
    ap.add_argument(
        "--party-dir", type=Path, help="katalog archiwum party (domyslnie archiwum/party)"
    )
    ap.add_argument(
        "--retry-max",
        type=int,
        default=4,
        help="ile razy ponowic party, ktore mialo linki, ale 0 pobranych (domyslnie 4)",
    )
    args = ap.parse_args()

    root_dir = Path(__file__).resolve().parent.parent
    party_root = args.party_dir or (load_archive_root(root_dir) / "party")
    cache_path = root_dir / "party_cache_local.json"
    retry_path = root_dir / "var" / "party_retry.json"

    today = time.strftime("%Y-%m-%d")
    cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - args.window_days * 86400))
    print(
        f"== Party Music Grabber | okno: {cutoff}..{today} | top={args.top} | retry-max={args.retry_max} =="
    )

    # rejestr ponowień: party, ktore mialy linki, ale 0 pobranych (siec itp.)
    retry = _load_retry(retry_path)

    # 1. party z okna + zapamietane do ponowienia (nawet poza oknem)
    print("[1/4] Pobieram listę party z Demozoo...")
    window_parties = fetch_all_parties(cutoff, args.refresh_list)
    window_parties.sort(key=lambda p: p.get("end_date") or "", reverse=True)
    by_id = {p.get("id"): p for p in window_parties if isinstance(p.get("id"), int)}
    retry_ids = sorted(retry.keys())
    for rid in retry_ids:
        by_id.setdefault(rid, {"id": rid, "name": f"(retry id={rid})", "end_date": ""})
    parties = [by_id[i] for i in sorted(by_id.keys())]
    in_window = len(window_parties)
    print(f"      -> {in_window} party w oknie, +{len(retry_ids)} do ponowienia = {len(parties)}")

    downloaded = skipped = 0
    for p in parties:
        pid = p.get("id")
        if not isinstance(pid, int):
            print("  (nieprawidłowy wpis party)")
            continue
        pname = p.get("name", "?")
        flag = " [RETRY]" if pid in retry else ""
        print(f"\n— {pname} (id={pid}, {p.get('end_date')}){flag}")
        detail = fetch_party_detail(pid)
        if not detail:
            print("  (brak szczegółów — DemoZoo API niedostępne; próba fallbacku Pouet+scene.org)")
            try:
                from pouet_scene_fallback import fallback_party

                fb_dl, fb_dup, fb_ranki, fb_st = fallback_party(
                    pname, p.get("end_date") or "", args.top, party_root, args.dry_run
                )
                print(f"    [fb] status={fb_st} nowe={fb_dl} dupy={fb_dup}")
                downloaded += fb_dl
                if fb_dl or fb_dup:
                    if pid in retry:
                        retry.pop(pid, None)
                    continue
                if fb_st == "waiting":
                    # ranki sa, plikow jeszcze nie ma — wpisz do rejestru ponowien
                    # (ponizej zwykla inkrementacja), zeby przyszla niedziela sprobowala
                    retry.setdefault(pid, 0)
            except Exception as exc:
                print(f"    [fb] blad fallbacku: {exc}")
            if pid in retry:
                retry[pid] = retry.get(pid, 0) + 1
                # Ten sam limit co przy nieudanym pobieraniu — bez niego party, ktorego
                # szczegolow nie da sie pobrac (np. HTTP 403 od Cloudflare), wisialo
                # w rejestrze na zawsze (zmierzone: 6 prob przy --retry-max 4).
                if retry[pid] >= args.retry_max:
                    print(
                        f"  ~ retry {pname!r}: {retry[pid]}/{args.retry_max} prób bez szczegółów, "
                        "wycofuję z rejestru"
                    )
                    retry.pop(pid, None)
            continue
        placements = get_music_placements(detail, args.top)
        if not placements:
            print("  (brak compo muzycznych)")
            if pid in retry:
                retry.pop(pid, None)
            continue
        party_downloaded = 0
        party_dupes = 0
        party_had_link = False
        for compo, placement, prod in placements:
            try:
                prod_id = prod.get("id")
                if not isinstance(prod_id, int):
                    raise ValueError("nieprawidłowe id produkcji")
                print(f"  [{compo}] {placement}. {prod.get('title')!r} (id={prod_id})")
                pdetail = fetch_prod_detail(prod_id)
                if not isinstance(pdetail, dict):
                    print("    (brak szczegółów produkcji)")
                    continue
                if _prod_has_links(pdetail):
                    party_had_link = True
                ok, sk, dp = process_production(
                    pdetail, compo, placement, pname, party_root, args.dry_run
                )
                downloaded += ok
                skipped += sk
                party_downloaded += ok
                party_dupes += dp
            except Exception as exc:
                print(f"    ! produkcja pominięta: {exc}")
                skipped += 1
            time.sleep(SLEEP_BETWEEN)

        # aktualizacja rejestru ponowień
        if pid in retry:
            if party_downloaded > 0 or party_dupes > 0:
                print(
                    f"  ~ retry {pname!r}: pliki obecne "
                    f"({party_downloaded} nowych, {party_dupes} duplikatów), usuwam z rejestru"
                )
                retry.pop(pid, None)
            else:
                retry[pid] += 1
                if retry[pid] >= args.retry_max:
                    print(
                        f"  ~ retry {pname!r}: {retry[pid]}/{args.retry_max} prób bez skutku, "
                        "wycofuję (pozostaje puste w archiwum)"
                    )
                    retry.pop(pid, None)
        elif party_had_link and party_downloaded == 0 and party_dupes == 0 and not args.dry_run:
            retry[pid] = 1
            print(
                "  ~ party miało linki do muzyki, ale 0 plików (ani nowych, ani duplikatów) "
                "pobranych — zapisuję do ponowienia"
            )

    print(
        f"\n== Wynik: {downloaded} plików {'w planie' if args.dry_run else 'pobranych'}, {skipped} pominiętych =="
    )
    print(f"[rejestr ponowień] {len(retry)} party w kolejce: {sorted(retry.keys())}")
    _save_retry(retry_path, retry)
    if not args.dry_run and not args.no_cache_rebuild:
        rebuild_cache(party_root, cache_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
