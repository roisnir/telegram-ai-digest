"""Previous / next links between the published digest pages (#56).

The links live in a marked block in each page, so they can be replaced later
without touching anything else.
"""
import logging
import os
import re
import stat
import tempfile
from datetime import datetime
from pathlib import Path

_PAGE_NAME_RE = re.compile(r'digest-(\d{4}-\d{2}-\d{2}-\d{4})\.html')

_START = '<!-- digest-nav:start -->'
_END = '<!-- digest-nav:end -->'
# Includes the newline written before the block, so removing it restores the page exactly.
_BLOCK_RE = re.compile(rf'\n{_START}.*?{_END}'.encode(), re.DOTALL)
# The block goes after each of these: top and bottom of the page.
_ANCHORS = (b'</header>', b'</main>')

# The approved mockup's rules, inside the block so that old pages get them too.
_CSS = (
    '.digest-nav{display:flex;justify-content:space-between;gap:.5rem;max-width:800px;margin:0 auto;padding:.75rem 1rem}'
    '.digest-nav a{display:flex;flex-direction:column;justify-content:center;min-height:48px;padding:.35rem .9rem;'
    'background:#fff;border:1px solid #d5d5de;border-radius:8px;color:#1a1a2e;text-decoration:none;'
    'font-weight:600;font-size:.95rem;line-height:1.35}'
    '.digest-nav a small{font-weight:400;color:#666}'
    '.digest-nav .next{margin-inline-start:auto;text-align:end}'
)


def time_of_day_label(hour: int) -> str:
    return "בוקר" if hour < 13 else "ערב"


def _published(directory: Path) -> list[str]:
    """Names of the published digests, oldest first. latest.html and other files are not digests."""
    return sorted(p.name for p in directory.iterdir() if _PAGE_NAME_RE.fullmatch(p.name))


def _link(css_class: str, href: str, title: str, detail: str) -> str:
    return f'<a class="{css_class}" href="{href}">{title}<small>{detail}</small></a>'


def _digest_link(css_class: str, name: str, title: str) -> str:
    published = datetime.strptime(_PAGE_NAME_RE.fullmatch(name)[1], '%Y-%m-%d-%H%M')
    return _link(css_class, name, title, f'{published:%d.%m}, {time_of_day_label(published.hour)}')


def _block(previous: str | None, following: str | None) -> str:
    links = ''
    if previous:
        links += _digest_link('prev', previous, '→ העדכון הקודם')
    if following:
        links += _digest_link('next', following, 'העדכון הבא ←')
    else:
        links += _link('next', '/archive/', 'לארכיון', 'כל העדכונים')
    return f'\n{_START}\n<style>{_CSS}</style>\n<nav class="digest-nav">{links}</nav>\n{_END}'


def _with_block(content: bytes, block: bytes) -> bytes | None:
    """``content`` with ``block`` as its only nav blocks, or None if the page isn't shaped as expected."""
    bare = _BLOCK_RE.sub(b'', content)
    if _START.encode() in bare or _END.encode() in bare:
        return None
    if any(bare.count(tag) != 1 for tag in _ANCHORS):
        return None
    for tag in _ANCHORS:
        bare = bare.replace(tag, tag + block)
    return bare


def _replace(page: Path, content: bytes) -> None:
    """Swap in new content in one step, so a reader never gets half a page.

    Permissions and modified time are kept: /archive/ lists the latter.
    """
    before = page.stat()
    # A dot name, so neither the archive listing nor _published() picks it up.
    fd, tmp = tempfile.mkstemp(dir=page.parent, prefix='.nav-', suffix='.tmp')
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(content)
        os.chmod(tmp, stat.S_IMODE(before.st_mode))
        os.utime(tmp, ns=(before.st_atime_ns, before.st_mtime_ns))
        os.replace(tmp, page)
    finally:
        Path(tmp).unlink(missing_ok=True)


def refresh_nav(directory: Path | str, around: str | None = None) -> None:
    """Bring the navigation of the published pages up to date. Unchanged pages are not rewritten.

    ``around`` names one page: only it and its two neighbours can have changed.
    """
    directory = Path(directory)
    names = _published(directory)
    positions = range(len(names))
    if around is not None:
        at = names.index(around)
        positions = positions[max(at - 1, 0):at + 2]
    for i in positions:
        name = names[i]
        page = directory / name
        block = _block(
            names[i - 1] if i > 0 else None,
            names[i + 1] if i + 1 < len(names) else None,
        ).encode()
        content = page.read_bytes()
        updated = _with_block(content, block)
        if updated is None:
            logging.warning(f"Navigation not added, unexpected page structure: {name}")
        elif updated != content:
            _replace(page, updated)
