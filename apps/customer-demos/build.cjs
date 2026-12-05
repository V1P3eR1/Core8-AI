'use strict';
/*
 * Builds the receptionist demo as one HTML file that opens from disk.
 * Scripts and the stylesheet are inlined and the CSP lists their sha256 hashes,
 * so the single file keeps the same no-network policy as the source page.
 *
 *   node build.cjs            -> dist/Core8-Receptionist-Offline.html
 */
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');

const SRC = path.join(__dirname, 'receptionist');
const OUT = path.join(__dirname, 'dist', 'Core8-Receptionist-Offline.html');

// Browsers hash inline content after turning CRLF into LF, so the build works in LF only.
const read = (name) => fs.readFileSync(path.join(SRC, name), 'utf8').replace(/\r\n/g, '\n');
const hash = (text) => "'sha256-" + crypto.createHash('sha256').update(text, 'utf8').digest('base64') + "'";

function build() {
  let html = read('index.html');
  const scripts = [];
  html = html.replace(/<script src="([^"]+)"><\/script>/g, (_, name) => {
    const body = read(name);
    if (/<\/script/i.test(body)) throw new Error(name + ' contains a closing script tag');
    scripts.push(body);
    return '<script>' + body + '</script>';
  });
  const css = read('styles.css');
  if (/<\/style/i.test(css)) throw new Error('styles.css contains a closing style tag');
  html = html.replace('<link rel="stylesheet" href="styles.css">', () => '<style>' + css + '</style>');
  html = html
    .replace("script-src 'self'", () => 'script-src ' + scripts.map(hash).join(' '))
    .replace("style-src 'self'", () => 'style-src ' + hash(css));
  const problems = verify(html);
  if (problems.length) throw new Error('build failed its own check: ' + problems.join('; '));
  return html;
}

// Returns a list of problems; empty means the file is self-contained and its CSP matches its content.
function verify(html) {
  const problems = [];
  const csp = /http-equiv="Content-Security-Policy"\s+content="([^"]+)"/.exec(html);
  if (!csp) return ['no CSP meta tag'];
  if (/'self'|unsafe-inline|unsafe-eval/.test(csp[1].replace("img-src 'self'", ''))) problems.push('CSP allows more than the hashed content');
  if (/<script[^>]+src=|<link[^>]+stylesheet/i.test(html)) problems.push('external script or stylesheet reference');
  const inline = (tag) => [...html.matchAll(new RegExp('<' + tag + '>([\\s\\S]*?)</' + tag + '>', 'g'))].map((m) => m[1]);
  const sources = ['fixtures.js', 'i18n.js', 'engine.js', 'app.js'].map(read);
  const scripts = inline('script');
  if (scripts.length !== sources.length) problems.push('expected ' + sources.length + ' inline scripts, found ' + scripts.length);
  scripts.forEach((body, i) => {
    if (!csp[1].includes(hash(body))) problems.push('script ' + (i + 1) + ' is not allowed by the CSP');
    if (body !== sources[i]) problems.push('script ' + (i + 1) + ' differs from its source file');
  });
  inline('style').forEach((body) => {
    if (!csp[1].includes(hash(body))) problems.push('stylesheet is not allowed by the CSP');
    if (body !== read('styles.css')) problems.push('stylesheet differs from styles.css');
  });
  return problems;
}

module.exports = { build, verify, OUT };

if (require.main === module) {
  const html = build();
  fs.mkdirSync(path.dirname(OUT), { recursive: true });
  fs.writeFileSync(OUT, html);
  console.log(OUT + ' ' + Buffer.byteLength(html) + ' bytes sha256 ' +
    crypto.createHash('sha256').update(html).digest('hex'));
}
