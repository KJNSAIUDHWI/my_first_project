/* 自动改卷 · 云端零知识前端加密引擎（RFC 8439 ChaCha20-Poly1305 + PBKDF2-SHA256）
 * 零外部依赖，兼容纯 HTTP 与 HTTPS，与 apps/cloud/crypto.py 字节级完全互通。
 */
(function (root) {
  "use strict";

  const MAGIC = new Uint8Array([0x41, 0x47, 0x45, 0x4e, 0x43, 0x31]); // "AGENC1"
  const NONCE_LEN = 12;
  const KEY_LEN = 32;
  const TAG_LEN = 16;
  const STORAGE_KEY = "ag_cloud_dk_v1";
  const AUTH_DOMAIN = "ag_auth_v1:";
  const UNLOCK_DOMAIN = "ag_unlk_v1:";

  // ---------------- 编解码工具 ----------------
  function utf8Encode(str) {
    if (typeof TextEncoder !== "undefined") {
      return new TextEncoder().encode(String(str || ""));
    }
    const s = unescape(encodeURIComponent(String(str || "")));
    const out = new Uint8Array(s.length);
    for (let i = 0; i < s.length; i++) out[i] = s.charCodeAt(i);
    return out;
  }

  function bytesToHex(u8) {
    let out = "";
    for (let i = 0; i < u8.length; i++) {
      out += (u8[i] < 16 ? "0" : "") + u8[i].toString(16);
    }
    return out;
  }

  function bytesToBase64(u8) {
    if (typeof Buffer !== "undefined" && typeof window === "undefined") {
      return Buffer.from(u8).toString("base64");
    }
    let bin = "";
    const chunk = 0x8000;
    for (let i = 0; i < u8.length; i += chunk) {
      bin += String.fromCharCode.apply(null, u8.subarray(i, i + chunk));
    }
    return btoa(bin);
  }

  function base64ToBytes(b64) {
    const clean = String(b64 || "").trim();
    if (typeof Buffer !== "undefined" && typeof window === "undefined") {
      return new Uint8Array(Buffer.from(clean, "base64"));
    }
    const bin = atob(clean);
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out;
  }

  function randomBytes(n) {
    const out = new Uint8Array(n);
    if (typeof crypto !== "undefined" && typeof crypto.getRandomValues === "function") {
      crypto.getRandomValues(out);
      return out;
    }
    if (typeof require === "function") {
      const nodeCrypto = require("crypto");
      out.set(nodeCrypto.randomBytes(n));
      return out;
    }
    throw new Error("当前运行环境缺少安全随机数生成器");
  }

  function constantTimeEqual(a, b) {
    if (!a || !b || a.length !== b.length) return false;
    let diff = 0;
    for (let i = 0; i < a.length; i++) diff |= a[i] ^ b[i];
    return diff === 0;
  }

  // ---------------- SHA-256 / HMAC-SHA256 / PBKDF2-SHA256 ----------------
  const SHA256_K = new Uint32Array([
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
  ]);
  const _SHA_W = new Uint32Array(64);

  function sha256(msg) {
    const len = msg.length;
    const bitLenHi = Math.floor(len / 0x20000000);
    const bitLenLo = (len << 3) >>> 0;
    const totalLen = ((len + 9 + 63) & ~63);
    const buf = new Uint8Array(totalLen);
    buf.set(msg);
    buf[len] = 0x80;
    const dv = new DataView(buf.buffer);
    dv.setUint32(totalLen - 8, bitLenHi, false);
    dv.setUint32(totalLen - 4, bitLenLo, false);

    let h0 = 0x6a09e667, h1 = 0xbb67ae85, h2 = 0x3c6ef372, h3 = 0xa54ff53a;
    let h4 = 0x510e527f, h5 = 0x9b05688c, h6 = 0x1f83d9ab, h7 = 0x5be0cd19;

    const w = _SHA_W;
    for (let off = 0; off < totalLen; off += 64) {
      for (let i = 0; i < 16; i++) {
        w[i] = dv.getUint32(off + i * 4, false);
      }
      for (let i = 16; i < 64; i++) {
        const x = w[i - 15];
        const s0 = ((x >>> 7) | (x << 25)) ^ ((x >>> 18) | (x << 14)) ^ (x >>> 3);
        const y = w[i - 2];
        const s1 = ((y >>> 17) | (y << 15)) ^ ((y >>> 19) | (y << 13)) ^ (y >>> 10);
        w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0;
      }
      let a = h0, b = h1, c = h2, d = h3, e = h4, f = h5, g = h6, h = h7;
      for (let i = 0; i < 64; i++) {
        const S1 = ((e >>> 6) | (e << 26)) ^ ((e >>> 11) | (e << 21)) ^ ((e >>> 25) | (e << 7));
        const ch = (e & f) ^ (~e & g);
        const t1 = (h + S1 + ch + SHA256_K[i] + w[i]) >>> 0;
        const S0 = ((a >>> 2) | (a << 30)) ^ ((a >>> 13) | (a << 19)) ^ ((a >>> 22) | (a << 10));
        const maj = (a & b) ^ (a & c) ^ (b & c);
        const t2 = (S0 + maj) >>> 0;
        h = g; g = f; f = e; e = (d + t1) >>> 0;
        d = c; c = b; b = a; a = (t1 + t2) >>> 0;
      }
      h0 = (h0 + a) >>> 0; h1 = (h1 + b) >>> 0; h2 = (h2 + c) >>> 0; h3 = (h3 + d) >>> 0;
      h4 = (h4 + e) >>> 0; h5 = (h5 + f) >>> 0; h6 = (h6 + g) >>> 0; h7 = (h7 + h) >>> 0;
    }

    const out = new Uint8Array(32);
    const odv = new DataView(out.buffer);
    odv.setUint32(0, h0, false); odv.setUint32(4, h1, false);
    odv.setUint32(8, h2, false); odv.setUint32(12, h3, false);
    odv.setUint32(16, h4, false); odv.setUint32(20, h5, false);
    odv.setUint32(24, h6, false); odv.setUint32(28, h7, false);
    return out;
  }

  function _hmacPrep(key) {
    const k = key.length > 64 ? sha256(key) : key;
    const ipad = new Uint8Array(64);
    const opad = new Uint8Array(64);
    ipad.fill(0x36);
    opad.fill(0x5c);
    for (let i = 0; i < k.length; i++) {
      ipad[i] ^= k[i];
      opad[i] ^= k[i];
    }
    return { ipad, opad };
  }

  function _hmacRun(prep, msg) {
    const inner = new Uint8Array(64 + msg.length);
    inner.set(prep.ipad, 0);
    inner.set(msg, 64);
    const h1 = sha256(inner);
    const outer = new Uint8Array(96);
    outer.set(prep.opad, 0);
    outer.set(h1, 64);
    return sha256(outer);
  }

  function pbkdf2Sha256Sync(passBytes, saltBytes, iters, dkLen) {
    const prep = _hmacPrep(passBytes);
    const out = new Uint8Array(dkLen);
    const blocks = Math.ceil(dkLen / 32);
    const saltBlock = new Uint8Array(saltBytes.length + 4);
    saltBlock.set(saltBytes, 0);
    const sdv = new DataView(saltBlock.buffer);

    for (let b = 1; b <= blocks; b++) {
      sdv.setUint32(saltBytes.length, b, false);
      let u = _hmacRun(prep, saltBlock);
      const t = new Uint8Array(u);
      for (let i = 1; i < iters; i++) {
        u = _hmacRun(prep, u);
        for (let j = 0; j < 32; j++) t[j] ^= u[j];
      }
      const off = (b - 1) * 32;
      const take = Math.min(32, dkLen - off);
      out.set(t.subarray(0, take), off);
    }
    return out;
  }

  async function pbkdf2Sha256(passBytes, saltBytes, iters, dkLen) {
    if (
      typeof crypto !== "undefined" &&
      crypto.subtle &&
      typeof crypto.subtle.importKey === "function" &&
      typeof crypto.subtle.deriveBits === "function"
    ) {
      try {
        const keyMat = await crypto.subtle.importKey("raw", passBytes, { name: "PBKDF2" }, false, ["deriveBits"]);
        const bits = await crypto.subtle.deriveBits(
          { name: "PBKDF2", salt: saltBytes, iterations: iters, hash: "SHA-256" },
          keyMat,
          dkLen * 8
        );
        return new Uint8Array(bits);
      } catch (_) {}
    }
    return pbkdf2Sha256Sync(passBytes, saltBytes, iters, dkLen);
  }

  // ---------------- RFC 8439 ChaCha20 ----------------
  function readU32LE(b, o) {
    return (b[o] | (b[o + 1] << 8) | (b[o + 2] << 16) | (b[o + 3] << 24)) >>> 0;
  }

  function writeU32LE(b, o, v) {
    b[o] = v & 0xff;
    b[o + 1] = (v >>> 8) & 0xff;
    b[o + 2] = (v >>> 16) & 0xff;
    b[o + 3] = (v >>> 24) & 0xff;
  }

  function chacha20Block(key, counter, nonce, outBlock) {
    const s0 = 0x61707865, s1 = 0x3320646e, s2 = 0x79622d32, s3 = 0x6b206574;
    const s4 = readU32LE(key, 0), s5 = readU32LE(key, 4), s6 = readU32LE(key, 8), s7 = readU32LE(key, 12);
    const s8 = readU32LE(key, 16), s9 = readU32LE(key, 20), s10 = readU32LE(key, 24), s11 = readU32LE(key, 28);
    const s12 = counter >>> 0;
    const s13 = readU32LE(nonce, 0), s14 = readU32LE(nonce, 4), s15 = readU32LE(nonce, 8);

    let x0 = s0, x1 = s1, x2 = s2, x3 = s3;
    let x4 = s4, x5 = s5, x6 = s6, x7 = s7;
    let x8 = s8, x9 = s9, x10 = s10, x11 = s11;
    let x12 = s12, x13 = s13, x14 = s14, x15 = s15;

    for (let i = 0; i < 10; i++) {
      // Column rounds
      x0 = (x0 + x4) >>> 0; x12 ^= x0; x12 = ((x12 << 16) | (x12 >>> 16)) >>> 0;
      x8 = (x8 + x12) >>> 0; x4 ^= x8; x4 = ((x4 << 12) | (x4 >>> 20)) >>> 0;
      x0 = (x0 + x4) >>> 0; x12 ^= x0; x12 = ((x12 << 8) | (x12 >>> 24)) >>> 0;
      x8 = (x8 + x12) >>> 0; x4 ^= x8; x4 = ((x4 << 7) | (x4 >>> 25)) >>> 0;

      x1 = (x1 + x5) >>> 0; x13 ^= x1; x13 = ((x13 << 16) | (x13 >>> 16)) >>> 0;
      x9 = (x9 + x13) >>> 0; x5 ^= x9; x5 = ((x5 << 12) | (x5 >>> 20)) >>> 0;
      x1 = (x1 + x5) >>> 0; x13 ^= x1; x13 = ((x13 << 8) | (x13 >>> 24)) >>> 0;
      x9 = (x9 + x13) >>> 0; x5 ^= x9; x5 = ((x5 << 7) | (x5 >>> 25)) >>> 0;

      x2 = (x2 + x6) >>> 0; x14 ^= x2; x14 = ((x14 << 16) | (x14 >>> 16)) >>> 0;
      x10 = (x10 + x14) >>> 0; x6 ^= x10; x6 = ((x6 << 12) | (x6 >>> 20)) >>> 0;
      x2 = (x2 + x6) >>> 0; x14 ^= x2; x14 = ((x14 << 8) | (x14 >>> 24)) >>> 0;
      x10 = (x10 + x14) >>> 0; x6 ^= x10; x6 = ((x6 << 7) | (x6 >>> 25)) >>> 0;

      x3 = (x3 + x7) >>> 0; x15 ^= x3; x15 = ((x15 << 16) | (x15 >>> 16)) >>> 0;
      x11 = (x11 + x15) >>> 0; x7 ^= x11; x7 = ((x7 << 12) | (x7 >>> 20)) >>> 0;
      x3 = (x3 + x7) >>> 0; x15 ^= x3; x15 = ((x15 << 8) | (x15 >>> 24)) >>> 0;
      x11 = (x11 + x15) >>> 0; x7 ^= x11; x7 = ((x7 << 7) | (x7 >>> 25)) >>> 0;

      // Diagonal rounds
      x0 = (x0 + x5) >>> 0; x15 ^= x0; x15 = ((x15 << 16) | (x15 >>> 16)) >>> 0;
      x10 = (x10 + x15) >>> 0; x5 ^= x10; x5 = ((x5 << 12) | (x5 >>> 20)) >>> 0;
      x0 = (x0 + x5) >>> 0; x15 ^= x0; x15 = ((x15 << 8) | (x15 >>> 24)) >>> 0;
      x10 = (x10 + x15) >>> 0; x5 ^= x10; x5 = ((x5 << 7) | (x5 >>> 25)) >>> 0;

      x1 = (x1 + x6) >>> 0; x12 ^= x1; x12 = ((x12 << 16) | (x12 >>> 16)) >>> 0;
      x11 = (x11 + x12) >>> 0; x6 ^= x11; x6 = ((x6 << 12) | (x6 >>> 20)) >>> 0;
      x1 = (x1 + x6) >>> 0; x12 ^= x1; x12 = ((x12 << 8) | (x12 >>> 24)) >>> 0;
      x11 = (x11 + x12) >>> 0; x6 ^= x11; x6 = ((x6 << 7) | (x6 >>> 25)) >>> 0;

      x2 = (x2 + x7) >>> 0; x13 ^= x2; x13 = ((x13 << 16) | (x13 >>> 16)) >>> 0;
      x8 = (x8 + x13) >>> 0; x7 ^= x8; x7 = ((x7 << 12) | (x7 >>> 20)) >>> 0;
      x2 = (x2 + x7) >>> 0; x13 ^= x2; x13 = ((x13 << 8) | (x13 >>> 24)) >>> 0;
      x8 = (x8 + x13) >>> 0; x7 ^= x8; x7 = ((x7 << 7) | (x7 >>> 25)) >>> 0;

      x3 = (x3 + x4) >>> 0; x14 ^= x3; x14 = ((x14 << 16) | (x14 >>> 16)) >>> 0;
      x9 = (x9 + x14) >>> 0; x4 ^= x9; x4 = ((x4 << 12) | (x4 >>> 20)) >>> 0;
      x3 = (x3 + x4) >>> 0; x14 ^= x3; x14 = ((x14 << 8) | (x14 >>> 24)) >>> 0;
      x9 = (x9 + x14) >>> 0; x4 ^= x9; x4 = ((x4 << 7) | (x4 >>> 25)) >>> 0;
    }

    writeU32LE(outBlock, 0, (x0 + s0) >>> 0);
    writeU32LE(outBlock, 4, (x1 + s1) >>> 0);
    writeU32LE(outBlock, 8, (x2 + s2) >>> 0);
    writeU32LE(outBlock, 12, (x3 + s3) >>> 0);
    writeU32LE(outBlock, 16, (x4 + s4) >>> 0);
    writeU32LE(outBlock, 20, (x5 + s5) >>> 0);
    writeU32LE(outBlock, 24, (x6 + s6) >>> 0);
    writeU32LE(outBlock, 28, (x7 + s7) >>> 0);
    writeU32LE(outBlock, 32, (x8 + s8) >>> 0);
    writeU32LE(outBlock, 36, (x9 + s9) >>> 0);
    writeU32LE(outBlock, 40, (x10 + s10) >>> 0);
    writeU32LE(outBlock, 44, (x11 + s11) >>> 0);
    writeU32LE(outBlock, 48, (x12 + s12) >>> 0);
    writeU32LE(outBlock, 52, (x13 + s13) >>> 0);
    writeU32LE(outBlock, 56, (x14 + s14) >>> 0);
    writeU32LE(outBlock, 60, (x15 + s15) >>> 0);
  }

  function chacha20Xor(key, counter, nonce, input) {
    const out = new Uint8Array(input.length);
    const block = new Uint8Array(64);
    let ctr = counter >>> 0;
    const full = input.length & ~63;
    for (let off = 0; off < full; off += 64) {
      chacha20Block(key, ctr, nonce, block);
      ctr = (ctr + 1) >>> 0;
      for (let i = 0; i < 64; i++) out[off + i] = input[off + i] ^ block[i];
    }
    if (full < input.length) {
      chacha20Block(key, ctr, nonce, block);
      for (let i = full; i < input.length; i++) out[i] = input[i] ^ block[i - full];
    }
    return out;
  }

  // ---------------- RFC 8439 Poly1305（10 x 13-bit limbs，零浮点溢出、零 BigInt 分配） ----------------
  function poly1305Mac(otk, chunks) {
    const pR = new Uint32Array(10);
    const c = new Uint8Array(16);
    c.set(otk.subarray(0, 16));
    c[3] &= 15; c[7] &= 15; c[11] &= 15; c[15] &= 15;
    c[4] &= 252; c[8] &= 252; c[12] &= 252;

    const mLimbs = new Uint32Array(10);
    const tmp17 = new Uint8Array(17);

    function bytesToLimbs13(buf, off, len, isFull) {
      tmp17.fill(0);
      for (let i = 0; i < len; i++) tmp17[i] = buf[off + i];
      if (isFull) tmp17[16] = 1; else tmp17[len] = 1;
      for (let i = 0; i < 10; i++) {
        const bit = i * 13;
        const byteIdx = bit >> 3;
        const shift = bit & 7;
        const v = tmp17[byteIdx] | (tmp17[byteIdx + 1] << 8) | ((tmp17[byteIdx + 2] || 0) << 16);
        mLimbs[i] = (v >>> shift) & 0x1fff;
      }
      return mLimbs;
    }

    for (let i = 0; i < 10; i++) {
      const bit = i * 13;
      const byteIdx = bit >> 3;
      const shift = bit & 7;
      const v = (c[byteIdx] || 0) | ((c[byteIdx + 1] || 0) << 8) | ((c[byteIdx + 2] || 0) << 16);
      pR[i] = (v >>> shift) & 0x1fff;
    }

    const r = pR;
    const rr = new Uint32Array(10);
    for (let i = 1; i < 10; i++) rr[i] = r[i] * 5;

    const h = new Float64Array(10);
    const d = new Float64Array(10);
    const blockBuf = new Uint8Array(16);
    let bufLen = 0;

    function addAndMul(blk, blkOff, len, isFull) {
      const m = bytesToLimbs13(blk, blkOff, len, isFull);
      for (let i = 0; i < 10; i++) h[i] += m[i];

      d[0] = h[0]*r[0] + h[1]*rr[9] + h[2]*rr[8] + h[3]*rr[7] + h[4]*rr[6] + h[5]*rr[5] + h[6]*rr[4] + h[7]*rr[3] + h[8]*rr[2] + h[9]*rr[1];
      d[1] = h[0]*r[1] + h[1]*r[0]  + h[2]*rr[9] + h[3]*rr[8] + h[4]*rr[7] + h[5]*rr[6] + h[6]*rr[5] + h[7]*rr[4] + h[8]*rr[3] + h[9]*rr[2];
      d[2] = h[0]*r[2] + h[1]*r[1]  + h[2]*r[0]  + h[3]*rr[9] + h[4]*rr[8] + h[5]*rr[7] + h[6]*rr[6] + h[7]*rr[5] + h[8]*rr[4] + h[9]*rr[3];
      d[3] = h[0]*r[3] + h[1]*r[2]  + h[2]*r[1]  + h[3]*r[0]  + h[4]*rr[9] + h[5]*rr[8] + h[6]*rr[7] + h[7]*rr[6] + h[8]*rr[5] + h[9]*rr[4];
      d[4] = h[0]*r[4] + h[1]*r[3]  + h[2]*r[2]  + h[3]*r[1]  + h[4]*r[0]  + h[5]*rr[9] + h[6]*rr[8] + h[7]*rr[7] + h[8]*rr[6] + h[9]*rr[5];
      d[5] = h[0]*r[5] + h[1]*r[4]  + h[2]*r[3]  + h[3]*r[2]  + h[4]*r[1]  + h[5]*r[0]  + h[6]*rr[9] + h[7]*rr[8] + h[8]*rr[7] + h[9]*rr[6];
      d[6] = h[0]*r[6] + h[1]*r[5]  + h[2]*r[4]  + h[3]*r[3]  + h[4]*r[2]  + h[5]*r[1]  + h[6]*r[0]  + h[7]*rr[9] + h[8]*rr[8] + h[9]*rr[7];
      d[7] = h[0]*r[7] + h[1]*r[6]  + h[2]*r[5]  + h[3]*r[4]  + h[4]*r[3]  + h[5]*r[2]  + h[6]*r[1]  + h[7]*r[0]  + h[8]*rr[9] + h[9]*rr[8];
      d[8] = h[0]*r[8] + h[1]*r[7]  + h[2]*r[6]  + h[3]*r[5]  + h[4]*r[4]  + h[5]*r[3]  + h[6]*r[2]  + h[7]*r[1]  + h[8]*r[0]  + h[9]*rr[9];
      d[9] = h[0]*r[9] + h[1]*r[8]  + h[2]*r[7]  + h[3]*r[6]  + h[4]*r[5]  + h[5]*r[4]  + h[6]*r[3]  + h[7]*r[2]  + h[8]*r[1]  + h[9]*r[0];

      let carry = 0;
      for (let i = 0; i < 10; i++) {
        const v = d[i] + carry;
        h[i] = v & 0x1fff;
        carry = Math.floor(v / 8192);
      }
      h[0] += carry * 5;
      carry = Math.floor(h[0] / 8192);
      h[0] &= 0x1fff;
      h[1] += carry;
    }

    for (let ci = 0; ci < chunks.length; ci++) {
      const chunk = chunks[ci];
      let off = 0;
      if (bufLen > 0) {
        const need = 16 - bufLen;
        if (chunk.length < need) {
          blockBuf.set(chunk, bufLen);
          bufLen += chunk.length;
          continue;
        }
        blockBuf.set(chunk.subarray(0, need), bufLen);
        addAndMul(blockBuf, 0, 16, true);
        off = need;
        bufLen = 0;
      }
      while (off + 16 <= chunk.length) {
        addAndMul(chunk, off, 16, true);
        off += 16;
      }
      if (off < chunk.length) {
        bufLen = chunk.length - off;
        blockBuf.set(chunk.subarray(off), 0);
      }
    }
    if (bufLen > 0) {
      addAndMul(blockBuf, 0, bufLen, false);
    }

    // 完全进位归约到 [0, 2^130 - 5)
    let carry = 0;
    for (let i = 0; i < 10; i++) {
      const v = h[i] + carry;
      h[i] = v & 0x1fff;
      carry = Math.floor(v / 8192);
    }
    h[0] += carry * 5;
    carry = Math.floor(h[0] / 8192);
    h[0] &= 0x1fff;
    for (let i = 1; i < 10; i++) {
      h[i] += carry;
      carry = Math.floor(h[i] / 8192);
      h[i] &= 0x1fff;
    }

    // 计算 g = h + 5 - 2^130；若未借位（即 h >= 2^130 - 5）则取 g
    const g = new Int32Array(10);
    let gc = 5;
    for (let i = 0; i < 10; i++) {
      const v = (h[i] | 0) + gc;
      g[i] = v & 0x1fff;
      gc = v >>> 13;
    }
    // gc == 1 表示 h + 5 >= 2^130，即 h >= p
    const mask = -gc;
    for (let i = 0; i < 10; i++) {
      h[i] = ((h[i] | 0) & ~mask) | (g[i] & mask);
    }

    // 10 个 13-bit limbs 重新打包回 16 字节小端 + s (otk[16..31]) mod 2^128
    const out = new Uint8Array(16);
    let bitAcc = 0;
    let bitCnt = 0;
    let outIdx = 0;
    for (let i = 0; i < 10 && outIdx < 16; i++) {
      bitAcc |= (h[i] | 0) << bitCnt;
      bitCnt += 13;
      while (bitCnt >= 8 && outIdx < 16) {
        out[outIdx++] = bitAcc & 0xff;
        bitAcc >>>= 8;
        bitCnt -= 8;
      }
    }
    let addCarry = 0;
    for (let i = 0; i < 16; i++) {
      const sum = out[i] + otk[16 + i] + addCarry;
      out[i] = sum & 0xff;
      addCarry = sum >>> 8;
    }
    return out;
  }

  function u64LEBytes(n) {
    const b = new Uint8Array(8);
    const lo = n >>> 0;
    const hi = Math.floor(n / 0x100000000) >>> 0;
    writeU32LE(b, 0, lo);
    writeU32LE(b, 4, hi);
    return b;
  }

  function pad16(len) {
    const rem = len & 15;
    return rem === 0 ? new Uint8Array(0) : new Uint8Array(16 - rem);
  }

  function aeadTag(key, nonce, aad, ciphertext) {
    const otkBlock = new Uint8Array(64);
    chacha20Block(key, 0, nonce, otkBlock);
    const otk = otkBlock.subarray(0, 32);
    const chunks = [];
    if (aad && aad.length > 0) {
      chunks.push(aad);
      const pa = pad16(aad.length);
      if (pa.length) chunks.push(pa);
    }
    if (ciphertext.length > 0) {
      chunks.push(ciphertext);
      const pc = pad16(ciphertext.length);
      if (pc.length) chunks.push(pc);
    }
    chunks.push(u64LEBytes(aad ? aad.length : 0));
    chunks.push(u64LEBytes(ciphertext.length));
    return poly1305Mac(otk, chunks);
  }

  // ---------------- 对外加密/解密 API ----------------
  function encryptBytes(plainU8, keyU8, aadU8) {
    if (!keyU8 || keyU8.length !== KEY_LEN) throw new Error("密钥长度必须为 32 字节");
    const plain = plainU8 instanceof Uint8Array ? plainU8 : new Uint8Array(plainU8);
    const aad = aadU8 ? (aadU8 instanceof Uint8Array ? aadU8 : new Uint8Array(aadU8)) : new Uint8Array(0);
    const nonce = randomBytes(NONCE_LEN);
    const ct = chacha20Xor(keyU8, 1, nonce, plain);
    const tag = aeadTag(keyU8, nonce, aad, ct);
    const out = new Uint8Array(MAGIC.length + NONCE_LEN + ct.length + TAG_LEN);
    out.set(MAGIC, 0);
    out.set(nonce, MAGIC.length);
    out.set(ct, MAGIC.length + NONCE_LEN);
    out.set(tag, MAGIC.length + NONCE_LEN + ct.length);
    return out;
  }

  function decryptBytes(blobU8, keyU8, aadU8) {
    if (!keyU8 || keyU8.length !== KEY_LEN) throw new Error("密钥长度必须为 32 字节");
    const blob = blobU8 instanceof Uint8Array ? blobU8 : new Uint8Array(blobU8);
    const minLen = MAGIC.length + NONCE_LEN + TAG_LEN;
    if (blob.length < minLen) throw new Error("密文长度不合法");
    for (let i = 0; i < MAGIC.length; i++) {
      if (blob[i] !== MAGIC[i]) throw new Error("密文头标识不匹配");
    }
    const aad = aadU8 ? (aadU8 instanceof Uint8Array ? aadU8 : new Uint8Array(aadU8)) : new Uint8Array(0);
    const nonce = blob.subarray(MAGIC.length, MAGIC.length + NONCE_LEN);
    const ct = blob.subarray(MAGIC.length + NONCE_LEN, blob.length - TAG_LEN);
    const gotTag = blob.subarray(blob.length - TAG_LEN);
    const expTag = aeadTag(keyU8, nonce, aad, ct);
    if (!constantTimeEqual(gotTag, expTag)) {
      throw new Error("密文校验失败（口令不匹配或数据损坏）");
    }
    return chacha20Xor(keyU8, 1, nonce, ct);
  }

  async function derivePasscodeKeys(passcode, kdfSalt, kdfIters) {
    const raw = utf8Encode(String(passcode || "").trim());
    const iters = Math.max(1000, Number(kdfIters) || 20000);
    const loginBytes = await pbkdf2Sha256(raw, utf8Encode(AUTH_DOMAIN + String(kdfSalt || "")), iters, 32);
    const unlockKey = await pbkdf2Sha256(raw, utf8Encode(UNLOCK_DOMAIN + String(kdfSalt || "")), iters, 32);
    return { loginToken: bytesToHex(loginBytes), unlockKey };
  }

  function sealKeyEnvelope(dataKeyU8, unlockKeyU8) {
    if (!dataKeyU8 || dataKeyU8.length !== KEY_LEN) throw new Error("dataKey 长度必须为 32 字节");
    return bytesToBase64(encryptBytes(dataKeyU8, unlockKeyU8));
  }

  function openKeyEnvelope(envelopeB64, unlockKeyU8) {
    const raw = base64ToBytes(envelopeB64);
    const dk = decryptBytes(raw, unlockKeyU8);
    if (dk.length !== KEY_LEN) throw new Error("密钥信封内容异常");
    return dk;
  }

  function saveDataKey(dataKeyU8) {
    try {
      if (typeof sessionStorage !== "undefined") {
        sessionStorage.setItem(STORAGE_KEY, bytesToBase64(dataKeyU8));
      }
    } catch (_) {}
  }

  function loadDataKey() {
    try {
      if (typeof sessionStorage === "undefined") return null;
      const b64 = sessionStorage.getItem(STORAGE_KEY);
      if (!b64) return null;
      const u8 = base64ToBytes(b64);
      return u8.length === KEY_LEN ? u8 : null;
    } catch (_) {
      return null;
    }
  }

  function clearDataKey() {
    try {
      if (typeof sessionStorage !== "undefined") {
        sessionStorage.removeItem(STORAGE_KEY);
      }
    } catch (_) {}
  }

  const api = {
    MAGIC,
    KEY_LEN,
    encryptBytes,
    decryptBytes,
    derivePasscodeKeys,
    sealKeyEnvelope,
    openKeyEnvelope,
    saveDataKey,
    loadDataKey,
    clearDataKey,
    bytesToBase64,
    base64ToBytes,
    bytesToHex,
    utf8Encode,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.CloudCrypto = api;
  }
})(typeof window !== "undefined" ? window : globalThis);
