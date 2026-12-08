import sys
import tempfile
import unittest
import zipfile
from dataclasses import replace
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
PIPELINE_DIR = PROJECT_ROOT / 'cli' / 'epubkit_pipeline'
sys.path.insert(0, str(PIPELINE_DIR))

from epub_processor import ProcessingOptions, process_epub  # noqa: E402
from font_keeper import MAX_DEVICE_FONT_BYTES  # noqa: E402

SFNT = b'\x00\x01\x00\x00' + b'\x00' * 60

CONTAINER = b'''<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>'''

FONTS = {
    'keep.ttf': SFNT,  # plain TrueType, named by a rule: kept
    'obf.otf': b'\x9a\x13' * 40,  # IDPF-obfuscated, named by a rule: kept (the device decodes it)
    'locked.ttf': b'\x11\x22' * 40,  # encrypted with a scheme the device can't undo: dropped
    'web.woff': b'wOFF' + b'\x00' * 60,  # WOFF, which the device can't parse: dropped
    'unused.ttf': SFNT,  # no rule names it: dropped
    'huge.ttf': SFNT + b'\x00' * MAX_DEVICE_FONT_BYTES,  # over the device's size limit: dropped
}

CSS = '''p { margin: 0; }
@font-face { font-family: "Keep"; src: url("../fonts/web.woff") format("woff"), url("../fonts/keep.ttf"); }
@font-face { font-family: Obf; font-weight: bold; src: url(../fonts/obf.otf); }
@font-face { font-family: "Locked"; src: url("../fonts/locked.ttf"); }
@font-face { font-family: "Web"; src: url("../fonts/web.woff"); }
@font-face { font-family: "Huge"; src: url("../fonts/huge.ttf"); }
h1 { font-family: "Keep", serif; }
'''

ENCRYPTION = b'''<?xml version="1.0"?>
<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container"
            xmlns:enc="http://www.w3.org/2001/04/xmlenc#">
  <enc:EncryptedData>
    <enc:EncryptionMethod Algorithm="http://www.idpf.org/2008/embedding"/>
    <enc:CipherData><enc:CipherReference URI="OEBPS/fonts/obf.otf"/></enc:CipherData>
  </enc:EncryptedData>
  <enc:EncryptedData>
    <enc:EncryptionMethod Algorithm="http://www.w3.org/2001/04/xmlenc#aes128-cbc"/>
    <enc:CipherData><enc:CipherReference URI="OEBPS/fonts/locked.ttf"/></enc:CipherData>
  </enc:EncryptedData>
</encryption>'''


def opf() -> bytes:
    fonts = ''.join(
        f'<item id="f{i}" href="fonts/{name}" media-type="application/vnd.ms-opentype"/>'
        for i, name in enumerate(FONTS)
    )
    return f'''<?xml version="1.0"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="uid">urn:uuid:12345678-1234-1234-1234-123456789abc</dc:identifier>
    <dc:title>Fonts</dc:title><dc:creator>Test</dc:creator><dc:language>en</dc:language>
  </metadata>
  <manifest>
    <item id="ch1" href="text/ch1.xhtml" media-type="application/xhtml+xml"/>
    <item id="css" href="styles/book.css" media-type="text/css"/>
    {fonts}
  </manifest>
  <spine><itemref idref="ch1"/></spine>
</package>'''.encode()


CHAPTER = b'''<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml"><head><title>c</title>
<link rel="stylesheet" type="text/css" href="../styles/book.css"/></head>
<body><h1>Title</h1><p>Some text.</p></body></html>'''


def write_epub(path: Path) -> None:
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr('mimetype', 'application/epub+zip', compress_type=zipfile.ZIP_STORED)
        z.writestr('META-INF/container.xml', CONTAINER)
        z.writestr('META-INF/encryption.xml', ENCRYPTION)
        z.writestr('OEBPS/content.opf', opf())
        z.writestr('OEBPS/text/ch1.xhtml', CHAPTER)
        z.writestr('OEBPS/styles/book.css', CSS)
        for name, data in FONTS.items():
            z.writestr(f'OEBPS/fonts/{name}', data)


class FontKeeperTests(unittest.TestCase):
    def optimize(self, **overrides):
        with tempfile.TemporaryDirectory() as tmp:
            src, out = Path(tmp) / 'in.epub', Path(tmp) / 'out.epub'
            write_epub(src)
            options = replace(ProcessingOptions(), generate_missing_cover=False, **overrides)
            process_epub(str(src), str(out), options)
            with zipfile.ZipFile(out) as z:
                return {n: z.read(n) for n in z.namelist()}

    def fonts_in(self, files):
        return sorted(Path(n).name for n in files if n.startswith('OEBPS/fonts/'))

    def test_keeps_only_the_fonts_the_device_can_draw(self):
        files = self.optimize()
        self.assertEqual(self.fonts_in(files), ['keep.ttf', 'obf.otf'])

        css = files['OEBPS/styles/book.css'].decode()
        self.assertEqual(css.count('@font-face'), 2)
        self.assertIn('src: url("../fonts/keep.ttf")', css)  # the WOFF alternative is dropped
        self.assertNotIn('web.woff', css)
        self.assertIn('font-weight: bold', css)
        self.assertIn('src: url("../fonts/obf.otf")', css)
        for gone in ('locked.ttf', 'huge.ttf', 'unused.ttf'):
            self.assertNotIn(gone, css)
        self.assertIn('font-family: "Keep", serif', css)

        manifest = files['OEBPS/content.opf'].decode()
        self.assertIn('fonts/keep.ttf', manifest)
        self.assertIn('fonts/obf.otf', manifest)
        self.assertNotIn('fonts/unused.ttf', manifest)
        self.assertNotIn('fonts/web.woff', manifest)

        # The device needs the obfuscated font's entry (and the unique identifier) to decode it.
        encryption = files['META-INF/encryption.xml'].decode()
        self.assertIn('OEBPS/fonts/obf.otf', encryption)
        self.assertNotIn('locked.ttf', encryption)
        self.assertIn('urn:uuid:12345678-1234-1234-1234-123456789abc', manifest)
        self.assertEqual(files['OEBPS/fonts/obf.otf'], FONTS['obf.otf'])  # left obfuscated

    def test_strip_all_fonts_removes_everything(self):
        files = self.optimize(keep_device_fonts=False)
        self.assertEqual(self.fonts_in(files), [])
        self.assertNotIn('@font-face', files['OEBPS/styles/book.css'].decode())
        self.assertNotIn('META-INF/encryption.xml', files)

    def test_no_remove_fonts_keeps_everything(self):
        files = self.optimize(remove_fonts=False)
        self.assertEqual(self.fonts_in(files), sorted(FONTS))


if __name__ == '__main__':
    unittest.main()
