// QR Model 2, byte mode, level L. Use a few larger sizes for long stage paths.
function qrMatrix(text) {
  const bytes = new TextEncoder().encode(text);
  // Version, data codewords, block count, parity bytes per block, alignment centers.
  const settings = [
    [1, 19, 1, 7, []],
    [2, 34, 1, 10, [6, 18]],
    [3, 55, 1, 15, [6, 22]],
    [4, 80, 1, 20, [6, 26]],
    [5, 108, 1, 26, [6, 30]],
    [6, 136, 2, 18, [6, 34]],
    [8, 194, 2, 24, [6, 24, 42]],
    [10, 274, 4, 18, [6, 28, 50]],
    [15, 523, 6, 22, [6, 26, 48, 70]],
    [20, 861, 8, 28, [6, 34, 62, 90]],
    [30, 1735, 15, 30, [6, 26, 52, 78, 104, 130]],
    [40, 2956, 25, 30, [6, 30, 58, 86, 114, 142, 170]],
  ].find(([v, capacity]) => bytes.length + (v < 10 ? 2 : 3) <= capacity);
  if (!settings) throw new RangeError("Link too long for a QR code");
  const [version, capacity, count, parity, centers] = settings;

  // Four mode bits (0100), 8 or 16 count bits, the bytes and a four-bit terminator.
  const data = version < 10 ? [0x40 | (bytes.length >> 4)] : [0x40, bytes.length >> 4];
  let tail = (bytes.length & 15) << 4;
  for (const byte of bytes) {
    data.push(tail | (byte >> 4));
    tail = (byte & 15) << 4;
  }
  data.push(tail);
  for (let i = 0; data.length < capacity; i++) data.push(i % 2 ? 0x11 : 0xec);

  // Reed-Solomon arithmetic in the QR field GF(256).
  function multiply(a, b) {
    let product = 0;
    while (b) {
      if (b & 1) product ^= a;
      a = (a << 1) ^ (a & 128 ? 0x11d : 0);
      b >>= 1;
    }
    return product;
  }

  const generator = [1];
  let root = 1;
  for (let i = 0; i < parity; i++) {
    generator.push(0);
    for (let j = i + 1; j > 0; j--) generator[j] ^= multiply(generator[j - 1], root);
    root = multiply(root, 2);
  }

  // Short blocks come first. Interleave data and error correction separately.
  const blocks = [], checks = [], words = [];
  let offset = 0;
  for (let i = 0; i < count; i++) {
    const length = Math.floor((capacity + i) / count);
    const block = data.slice(offset, offset + length);
    offset += length;
    blocks.push(block);
    const work = block.concat(Array(parity).fill(0));
    for (let j = 0; j < length; j++) {
      for (let k = 1; k <= parity; k++) work[j + k] ^= multiply(work[j], generator[k]);
    }
    checks.push(work.slice(length));
  }
  for (const group of [blocks, checks]) {
    for (let col = 0; col < group[count - 1].length; col++) {
      for (const block of group) if (col < block.length) words.push(block[col]);
    }
  }

  const size = 17 + 4 * version;
  const grid = Array.from({ length: size }, () => Array(size).fill(null));
  function pattern(cx, cy, radius) {
    for (let y = Math.max(0, cy - radius); y <= Math.min(size - 1, cy + radius); y++) {
      for (let x = Math.max(0, cx - radius); x <= Math.min(size - 1, cx + radius); x++) {
        const distance = Math.max(Math.abs(cx - x), Math.abs(cy - y));
        grid[y][x] = radius === 4 ? distance !== 2 && distance !== 4 : distance !== 1;
      }
    }
  }
  pattern(3, 3, 4);
  pattern(size - 4, 3, 4);
  pattern(3, size - 4, 4);
  for (const y of centers) {
    for (const x of centers) if (grid[y][x] === null) pattern(x, y, 2);
  }
  for (let i = 8; i < size - 8; i++) {
    grid[6][i] = grid[i][6] = i % 2 === 0;
  }

  // Two copies of the format bits for level L, checkerboard mask 0.
  for (let i = 0; i < 15; i++) {
    const dark = Boolean(0x77c4 & (1 << i));
    if (i < 8) grid[i < 6 ? i : i + 1][8] = grid[8][size - 1 - i] = dark;
    else grid[8][i === 8 ? 7 : 14 - i] = grid[size - 15 + i][8] = dark;
  }
  grid[size - 8][8] = true;
  if (version >= 7) {
    // The version number is protected by a 12-bit BCH remainder.
    let bits = version << 12;
    for (let i = 5; i >= 0; i--) {
      if (bits & (1 << (i + 12))) bits ^= 0x1f25 << i;
    }
    bits |= version << 12;
    for (let i = 0; i < 18; i++) {
      const x = size - 11 + i % 3, y = Math.floor(i / 3);
      grid[y][x] = grid[x][y] = Boolean(bits & (1 << i));
    }
  }

  // Fill unreserved pairs of columns from the bottom right, skipping timing column 6.
  let bit = 0, up = true;
  for (let right = size - 1; right > 0; right -= 2) {
    if (right === 6) right--;
    for (let row = 0; row < size; row++) {
      const y = up ? size - 1 - row : row;
      for (let x = right; x >= right - 1; x--) {
        if (grid[y][x] !== null) continue;
        const dark = Boolean(words[bit >> 3] & (128 >> (bit % 8)));
        grid[y][x] = dark !== ((x + y) % 2 === 0);
        bit++;
      }
    }
    up = !up;
  }
  return grid;
}
