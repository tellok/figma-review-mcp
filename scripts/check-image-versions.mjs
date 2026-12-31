import { createHash } from 'node:crypto';
import { exportImages } from '../dist/src/images.js';

const [fileKey, ids, before, after] = process.argv.slice(2);
const key = process.env.FIGMA_API_KEY;
if (!key || !fileKey || !ids || ids.includes(',') || !before || !after || before === after)
  throw Error('Set FIGMA_API_KEY and pass FILE_KEY NODE_ID OLD_VERSION NEW_VERSION');

async function digest(version) {
  const { results: [image] } = await exportImages({fileKey, ids, version}, key);
  if (!image.url) throw Error(image.error);
  const response = await fetch(image.url, {redirect:'error', signal:AbortSignal.timeout(90000)})
    .catch(() => { throw Error('PNG download failed'); });
  if (!response.ok) throw Error('PNG download HTTP ' + response.status);
  const hash = createHash('sha256');
  let header = Buffer.alloc(0);
  let size = 0;
  for await (const chunk of response.body) {
    size += chunk.length;
    if (size > 160 * 1024 * 1024) throw Error('Oversized PNG');
    if (header.length < 24) header = Buffer.concat([header, chunk.subarray(0,24-header.length)]);
    hash.update(chunk);
  }
  if (header.length < 24 || header.toString('hex',0,8) !== '89504e470d0a1a0a')
    throw Error('Expected a PNG');
  const sha256 = hash.digest('hex');
  console.log({version, width:header.readUInt32BE(16), height:header.readUInt32BE(20), size, sha256});
  return sha256;
}
if (await digest(before) === await digest(after))
  throw Error('Identical PNG bytes. Version behavior is inconclusive.');
