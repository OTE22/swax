// Makes swax-<version>.vsix, the file VS Code installs, with nothing but Node: node build.js
'use strict';
const fs = require('node:fs'), path = require('node:path'), zlib = require('node:zlib');

const pkg = JSON.parse(fs.readFileSync(path.join(__dirname, 'package.json'), 'utf8'));
const FILES = ['package.json', 'README.md', ...['src', 'media'].flatMap((d) => fs.readdirSync(path.join(__dirname, d)).sort().map((f) => `${d}/${f}`))];
const xml = (s) => String(s).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

const manifest = `<?xml version="1.0" encoding="utf-8"?>
<PackageManifest Version="2.0.0" xmlns="http://schemas.microsoft.com/developer/vsx-schema/2011" xmlns:d="http://schemas.microsoft.com/developer/vsx-schema-design/2011">
  <Metadata>
    <Identity Language="en-US" Id="${xml(pkg.name)}" Version="${xml(pkg.version)}" Publisher="${xml(pkg.publisher)}"/>
    <DisplayName>${xml(pkg.displayName)}</DisplayName>
    <Description xml:space="preserve">${xml(pkg.description)}</Description>
    <Tags>${xml(pkg.keywords.join(','))}</Tags>
    <Categories>${xml(pkg.categories.join(','))}</Categories>
    <GalleryFlags>Public</GalleryFlags>
    <Properties>
      <Property Id="Microsoft.VisualStudio.Code.Engine" Value="${xml(pkg.engines.vscode)}"/>
      <Property Id="Microsoft.VisualStudio.Code.ExtensionKind" Value="${xml(pkg.extensionKind.join(','))}"/>
      <Property Id="Microsoft.VisualStudio.Services.Links.Source" Value="${xml(pkg.repository.url)}"/>
      <Property Id="Microsoft.VisualStudio.Services.Links.Learn" Value="${xml(pkg.homepage)}"/>
      <Property Id="Microsoft.VisualStudio.Services.Links.Support" Value="${xml(pkg.bugs.url)}"/>
    </Properties>
    <Icon>extension/${xml(pkg.icon)}</Icon>
  </Metadata>
  <Installation><InstallationTarget Id="Microsoft.VisualStudio.Code"/></Installation>
  <Dependencies/>
  <Assets>
    <Asset Type="Microsoft.VisualStudio.Code.Manifest" Path="extension/package.json" Addressable="true"/>
    <Asset Type="Microsoft.VisualStudio.Services.Content.Details" Path="extension/README.md" Addressable="true"/>
    <Asset Type="Microsoft.VisualStudio.Services.Icons.Default" Path="extension/${xml(pkg.icon)}" Addressable="true"/>
  </Assets>
</PackageManifest>`;
const types = `<?xml version="1.0" encoding="utf-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">${Object.entries({
  json: 'application/json', js: 'application/javascript', css: 'text/css', svg: 'image/svg+xml', png: 'image/png', md: 'text/markdown', vsixmanifest: 'text/xml',
}).map(([e, t]) => `<Default Extension=".${e}" ContentType="${t}"/>`).join('')}</Types>`;

/** A plain zip file; fixed dates, so the same source always gives the same bytes. */
function zip(entries) {
  const parts = [], index = [];
  let at = 0;
  for (const [name, data] of entries) {
    const n = Buffer.from(name), z = zlib.deflateRawSync(data, { level: 9 }), h = Buffer.alloc(30);
    h.writeUInt32LE(0x04034b50, 0); h.writeUInt16LE(20, 4); h.writeUInt16LE(0x0800, 6); h.writeUInt16LE(8, 8); h.writeUInt16LE(0x21, 12);
    h.writeUInt32LE(zlib.crc32(data), 14); h.writeUInt32LE(z.length, 18); h.writeUInt32LE(data.length, 22); h.writeUInt16LE(n.length, 26);
    const c = Buffer.alloc(46);
    c.writeUInt32LE(0x02014b50, 0); c.writeUInt16LE(20, 4); h.copy(c, 6, 4, 30); c.writeUInt32LE(at, 42);
    parts.push(h, n, z); index.push(c, n); at += 30 + n.length + z.length;
  }
  const dir = Buffer.concat(index), end = Buffer.alloc(22);
  end.writeUInt32LE(0x06054b50, 0); end.writeUInt16LE(entries.length, 8); end.writeUInt16LE(entries.length, 10); end.writeUInt32LE(dir.length, 12); end.writeUInt32LE(at, 16);
  return Buffer.concat([...parts, dir, end]);
}

const out = path.join(__dirname, `${pkg.name}-${pkg.version}.vsix`);
fs.writeFileSync(out, zip([
  ['extension.vsixmanifest', Buffer.from(manifest)], ['[Content_Types].xml', Buffer.from(types)],
  ...FILES.map((f) => [`extension/${f}`, fs.readFileSync(path.join(__dirname, f))]),
]));
console.log(`${out} (${FILES.length} files, ${Math.round(fs.statSync(out).size / 1024)} KB)`);
