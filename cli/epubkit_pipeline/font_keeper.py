"""
Keep the embedded fonts CrossPoint can draw (publisher fonts) and strip the rest.

Mirrors the firmware web optimizer (src/network/html/js/epub-optimizer.js, collectUsableFontPaths
and rewriteFontFace) so a book optimized here keeps the same fonts as one optimized on the device:

- a font is kept when it is a TrueType/OpenType file (or one META-INF/encryption.xml says is
  obfuscated with the IDPF or Adobe scheme, which the device undoes), no larger than 4 MB, and an
  @font-face rule in a stylesheet file names it;
- each kept @font-face rule is rewritten to a single src url() pointing at that font;
- every other font file, @font-face rule, manifest item and encryption.xml entry is removed.

Devices without PSRAM (X3, X4) ignore the fonts; they only cost download size there.
"""

import os
import re
from urllib.parse import unquote

from lxml import etree

# BookFontSystem MAX_FONT_BYTES.
MAX_DEVICE_FONT_BYTES = 4 * 1024 * 1024
# CssParser StackBuffer::CAPACITY: the device skips longer @font-face bodies.
MAX_DEVICE_FONT_FACE_BODY = 1024
# The device resolves font hrefs into a fixed path buffer.
MAX_DEVICE_FONT_FACE_HREF = 255
# FontObfuscation::methodForAlgorithm: the schemes the device undoes.
DEVICE_FONT_OBFUSCATION = {
    'http://www.idpf.org/2008/embedding',
    'http://ns.adobe.com/pdf/enc#RC',
}
# TrueType, 'OTTO', 'true', 'ttcf'.
SFNT_MAGICS = {b'\x00\x01\x00\x00', b'OTTO', b'true', b'ttcf'}

ENC_NS = 'http://www.w3.org/2001/04/xmlenc#'
ENCRYPTION_XML = os.path.join('META-INF', 'encryption.xml')

FONT_FACE_RE = re.compile(r'@font-face(?:\s|/\*.*?\*/)*\{[^{}]*\}', re.I | re.S)
FONT_FACE_PREFIX_RE = re.compile(r'^@font-face(?:\s|/\*.*?\*/)*\{', re.I | re.S)
CSS_COMMENT_RE = re.compile(r'/\*.*?\*/', re.S)
CSS_URL_RE = re.compile(r'''url\(\s*(?:"([^"]*)"|'([^']*)'|([^'")]*))\s*\)''', re.I)


def _norm(path: str) -> str:
    return os.path.normpath(os.path.abspath(path))


def _encryption_entries(epub_dir: str):
    """(tree, [(EncryptedData element, algorithm, absolute font path)]) or (None, [])."""
    enc_path = os.path.join(epub_dir, ENCRYPTION_XML)
    if not os.path.exists(enc_path):
        return None, []
    try:
        tree = etree.parse(enc_path)
    except Exception:
        return None, []
    entries = []
    for data in tree.getroot().iter(f'{{{ENC_NS}}}EncryptedData'):
        method = data.find(f'{{{ENC_NS}}}EncryptionMethod')
        ref = data.find(f'.//{{{ENC_NS}}}CipherReference')
        if ref is None:
            continue
        uri = unquote(ref.get('URI', '')).lstrip('/')
        algorithm = method.get('Algorithm', '') if method is not None else ''
        entries.append((data, algorithm, _norm(os.path.join(epub_dir, uri))))
    return tree, entries


def deobfuscatable_fonts(epub_dir: str) -> set[str]:
    """Absolute paths encryption.xml marks as obfuscated with a scheme the device undoes."""
    _, entries = _encryption_entries(epub_dir)
    return {path for _, algorithm, path in entries if algorithm in DEVICE_FONT_OBFUSCATION}


def loadable_fonts(font_files: list[str], obfuscated: set[str]) -> set[str]:
    """Fonts the device can parse and fits within its size limit."""
    loadable = set()
    for font in font_files:
        path = _norm(font)
        try:
            size = os.path.getsize(path)
            if size < 4 or size > MAX_DEVICE_FONT_BYTES:
                continue
            with open(path, 'rb') as f:
                magic = f.read(4)
        except OSError:
            continue
        if path in obfuscated or magic in SFNT_MAGICS:
            loadable.add(path)
    return loadable


def _split_declarations(body: str) -> list[str]:
    """Split a declaration block on ';' outside quotes and parentheses (data: URIs hold ';')."""
    decls, start, depth, quote = [], 0, 0, None
    for i, c in enumerate(body):
        if quote:
            if c == quote:
                quote = None
        elif c in '"\'':
            quote = c
        elif c == '(':
            depth += 1
        elif c == ')':
            depth = max(0, depth - 1)
        elif c == ';' and depth == 0:
            decls.append(body[start:i])
            start = i + 1
    decls.append(body[start:])
    return decls


def rewrite_font_face(rule: str, css_path: str, loadable: set[str], epub_dir: str):
    """(kept font path, rewritten rule) for a rule naming a loadable font, else None."""
    body = CSS_COMMENT_RE.sub('', FONT_FACE_PREFIX_RE.sub('', rule, count=1)[:-1])
    decls = [d.strip() for d in _split_declarations(body) if d.strip()]

    def is_src(d):
        return re.match(r'^src\s*:', d, re.I) is not None

    families = [d for d in decls if re.match(r'^font-family\s*:', d, re.I)]
    if not families:
        return None
    family = re.sub(r'^[^:]*:\s*', '', families[-1])
    family = re.sub(r'''^(["'])(.*)\1$''', r'\2', family)
    if not family:
        return None
    srcs = [d for d in decls if is_src(d)]
    if not srcs:
        return None
    css_dir = os.path.dirname(css_path)
    # The stylesheet's folder as a path inside the EPUB, with its trailing '/'.
    rel_dir = os.path.relpath(css_dir, epub_dir).replace(os.sep, '/')
    css_dir_len = 0 if rel_dir == '.' else len((rel_dir + '/').encode('utf-8'))
    for m in CSS_URL_RE.finditer(srcs[-1]):
        url = (m.group(1) if m.group(1) is not None else m.group(2) if m.group(2) is not None else m.group(3))
        url = re.split(r'[?#]', url.strip())[0]
        if not url or url.startswith('data:') or ')' in url:
            continue
        if css_dir_len + len(url.encode('utf-8')) > MAX_DEVICE_FONT_FACE_HREF:
            continue
        path = _norm(os.path.join(css_dir, unquote(url)))
        if path not in loadable:
            continue
        quote = "'" if '"' in url else '"'
        kept = [d for d in decls if not is_src(d)] + [f'src: url({quote}{url}{quote})']
        kept_body = f" {'; '.join(kept)}; "
        if len(kept_body.encode('utf-8')) > MAX_DEVICE_FONT_FACE_BODY:
            return None
        return path, f'@font-face {{{kept_body}}}'
    return None


def keep_device_fonts_in_css(css_text: str, css_path: str, loadable: set[str], epub_dir: str):
    """(css, kept font paths, @font-face rules removed): each rule rewritten or dropped."""
    kept_paths, removed = set(), 0

    def replace(match):
        nonlocal removed
        kept = rewrite_font_face(match.group(0), css_path, loadable, epub_dir)
        if kept is None:
            removed += 1
            return ''
        kept_paths.add(kept[0])
        return kept[1]

    return FONT_FACE_RE.sub(replace, css_text), kept_paths, removed


def prune_encryption_xml(epub_dir: str, removed_fonts: list[str]) -> int:
    """Drop encryption.xml entries for deleted fonts; delete the file when nothing is left."""
    tree, entries = _encryption_entries(epub_dir)
    if tree is None:
        return 0
    gone = {_norm(p) for p in removed_fonts}
    dropped = 0
    for data, _, path in entries:
        if path in gone:
            data.getparent().remove(data)
            dropped += 1
    if not dropped:
        return 0
    enc_path = os.path.join(epub_dir, ENCRYPTION_XML)
    if len(tree.getroot()) == 0:
        os.unlink(enc_path)
    else:
        tree.write(enc_path, xml_declaration=True, encoding='utf-8')
    return dropped
