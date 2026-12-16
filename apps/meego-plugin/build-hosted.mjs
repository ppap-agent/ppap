import { createHash } from 'node:crypto';
import { mkdir, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { gzipSync } from 'node:zlib';
import { build } from 'esbuild';

// Ship one document so an update or rollback cannot mix two releases' styles and scripts.
const { outputFiles } = await build({
  absWorkingDir: import.meta.dirname,
  entryPoints: ['src/hosted/main.tsx'],
  outfile: 'index.js',
  bundle: true,
  write: false,
  minify: true,
  target: 'es2020',
  charset: 'utf8',
  define: { 'process.env.NODE_ENV': '"production"' },
});

const script = outputFiles.find(file => file.path.endsWith('.js')).text;
const style = outputFiles.find(file => file.path.endsWith('.css')).text;
const scriptHash = createHash('sha256').update(script).digest('base64');
const version = createHash('sha256').update(script).update('\0').update(style).digest('hex');
const html = `<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="ppap-ui" content="${version}">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'sha256-${scriptHash}'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'">
<title>PPAP 审核</title>
<style>${style}</style>
</head>
<body><div id="root"></div><script>${script}</script></body>
</html>
`;

const directory = process.argv[2] ?? join(import.meta.dirname, 'hosted-dist');
await mkdir(directory, { recursive: true });
await writeFile(join(directory, 'index.html'), html);
console.log(`ppap-ui ${version} · ${gzipSync(html).length} bytes gzip`);
