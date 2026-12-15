/**
 * Zero-dependency ISO/IEC 18004 QR Code encoder (Byte mode, ECC Level L, Versions 1-10)
 * with compact Unicode half-block terminal rendering.
 */

// ECC Level L specifications for Versions 1..10:
// [totalCodewords, ecPerBlock, group1Blocks, group1Data, group2Blocks, group2Data]
const VERSION_SPECS: ReadonlyArray<readonly [number, number, number, number, number, number]> = [
  [0, 0, 0, 0, 0, 0], // unused index 0
  [26, 7, 1, 19, 0, 0], // V1: 17 bytes
  [44, 10, 1, 34, 0, 0], // V2: 32 bytes
  [70, 15, 1, 55, 0, 0], // V3: 53 bytes
  [100, 20, 1, 80, 0, 0], // V4: 78 bytes
  [134, 26, 1, 108, 0, 0], // V5: 106 bytes
  [172, 18, 2, 68, 0, 0], // V6: 134 bytes
  [196, 20, 2, 78, 0, 0], // V7: 154 bytes
  [242, 24, 2, 97, 0, 0], // V8: 192 bytes
  [292, 30, 2, 116, 0, 0], // V9: 230 bytes
  [346, 18, 2, 68, 2, 69], // V10: 271 bytes
]

const ALIGNMENT_CENTERS: ReadonlyArray<readonly number[]> = [
  [],
  [],
  [6, 18],
  [6, 22],
  [6, 26],
  [6, 30],
  [6, 34],
  [6, 22, 38],
  [6, 24, 42],
  [6, 26, 46],
  [6, 28, 50],
]

// GF(256) with primitive polynomial x^8 + x^4 + x^3 + x^2 + 1 (0x11d)
const GF_EXP = new Uint8Array(512)
const GF_LOG = new Uint8Array(256)
{
  let x = 1
  for (let i = 0; i < 255; i += 1) {
    GF_EXP[i] = x
    GF_LOG[x] = i
    x <<= 1
    if (x & 0x100) x ^= 0x11d
  }
  for (let i = 255; i < 512; i += 1) {
    GF_EXP[i] = GF_EXP[i - 255]
  }
}

function gfMul(a: number, b: number): number {
  if (a === 0 || b === 0) return 0
  return GF_EXP[GF_LOG[a] + GF_LOG[b]]
}

function rsGeneratorPoly(degree: number): Uint8Array {
  let poly: Uint8Array = new Uint8Array([1])
  for (let i = 0; i < degree; i += 1) {
    const next = new Uint8Array(poly.length + 1)
    const factor = GF_EXP[i]
    for (let j = 0; j < poly.length; j += 1) {
      next[j] ^= poly[j]
      next[j + 1] ^= gfMul(poly[j], factor)
    }
    poly = next
  }
  return poly
}

function rsComputeEcc(data: Uint8Array, ecCount: number): Uint8Array {
  const gen = rsGeneratorPoly(ecCount)
  const rem = new Uint8Array(ecCount)
  for (let i = 0; i < data.length; i += 1) {
    const factor = data[i] ^ rem[0]
    for (let j = 0; j < ecCount - 1; j += 1) {
      rem[j] = rem[j + 1] ^ gfMul(gen[j + 1], factor)
    }
    rem[ecCount - 1] = gfMul(gen[ecCount], factor)
  }
  return rem
}

function selectVersion(byteLen: number): number {
  for (let v = 1; v < VERSION_SPECS.length; v += 1) {
    const [, , g1b, g1d, g2b, g2d] = VERSION_SPECS[v]
    const totalDataBytes = g1b * g1d + g2b * g2d
    const countBits = v <= 9 ? 8 : 16
    const overheadBits = 4 + countBits
    const capacityBytes = Math.floor((totalDataBytes * 8 - overheadBits) / 8)
    if (byteLen <= capacityBytes) return v
  }
  return -1
}

function encodeDataCodewords(bytes: Uint8Array, version: number): Uint8Array {
  const [, , g1b, g1d, g2b, g2d] = VERSION_SPECS[version]
  const totalDataBytes = g1b * g1d + g2b * g2d
  const bits: number[] = []
  const pushBits = (val: number, len: number) => {
    for (let i = len - 1; i >= 0; i -= 1) {
      bits.push((val >>> i) & 1)
    }
  }

  // Byte mode indicator (0100) + character count
  pushBits(0b0100, 4)
  pushBits(bytes.length, version <= 9 ? 8 : 16)
  for (const b of bytes) pushBits(b, 8)

  // Terminator (up to 4 zero bits)
  const capacityBits = totalDataBytes * 8
  const term = Math.min(4, capacityBits - bits.length)
  for (let i = 0; i < term; i += 1) bits.push(0)
  while (bits.length % 8 !== 0) bits.push(0)

  const out = new Uint8Array(totalDataBytes)
  for (let i = 0; i < bits.length / 8; i += 1) {
    let val = 0
    for (let j = 0; j < 8; j += 1) val = (val << 1) | bits[i * 8 + j]
    out[i] = val
  }
  const padBytes = [0xec, 0x11]
  for (let i = bits.length / 8, p = 0; i < totalDataBytes; i += 1, p ^= 1) {
    out[i] = padBytes[p]
  }
  return out
}

function interleaveBlocks(data: Uint8Array, version: number): Uint8Array {
  const [totalCodewords, ecPerBlock, g1b, g1d, g2b, g2d] = VERSION_SPECS[version]
  const dataBlocks: Uint8Array[] = []
  const ecBlocks: Uint8Array[] = []
  let offset = 0
  for (let i = 0; i < g1b; i += 1) {
    const slice = data.subarray(offset, offset + g1d)
    dataBlocks.push(slice)
    ecBlocks.push(rsComputeEcc(slice, ecPerBlock))
    offset += g1d
  }
  for (let i = 0; i < g2b; i += 1) {
    const slice = data.subarray(offset, offset + g2d)
    dataBlocks.push(slice)
    ecBlocks.push(rsComputeEcc(slice, ecPerBlock))
    offset += g2d
  }

  const result = new Uint8Array(totalCodewords)
  let idx = 0
  const maxDataLen = Math.max(g1d, g2d)
  for (let col = 0; col < maxDataLen; col += 1) {
    for (const block of dataBlocks) {
      if (col < block.length) result[idx++] = block[col]
    }
  }
  for (let col = 0; col < ecPerBlock; col += 1) {
    for (const block of ecBlocks) {
      result[idx++] = block[col]
    }
  }
  return result
}

function bchFormatBits(mask: number): number {
  // ECC Level L = 0b01
  const data = (0b01 << 3) | mask
  let rem = data
  for (let i = 0; i < 10; i += 1) {
    rem = (rem << 1) ^ ((rem >>> 9) * 0x537)
  }
  return ((data << 10) | rem) ^ 0x5412
}

function bchVersionBits(version: number): number {
  let rem = version
  for (let i = 0; i < 12; i += 1) {
    rem = (rem << 1) ^ ((rem >>> 11) * 0x1f25)
  }
  return (version << 12) | rem
}

function drawFunctionPatterns(version: number): { modules: boolean[][]; isFunc: boolean[][] } {
  const size = version * 4 + 17
  const modules = Array.from({ length: size }, () => Array<boolean>(size).fill(false))
  const isFunc = Array.from({ length: size }, () => Array<boolean>(size).fill(false))

  const setFunc = (r: number, c: number, dark: boolean) => {
    if (r < 0 || r >= size || c < 0 || c >= size) return
    modules[r][c] = dark
    isFunc[r][c] = true
  }

  // Timing patterns
  for (let i = 0; i < size; i += 1) {
    setFunc(6, i, i % 2 === 0)
    setFunc(i, 6, i % 2 === 0)
  }

  // Finder patterns + 1-module separators
  const drawFinder = (cr: number, cc: number) => {
    for (let dr = -4; dr <= 4; dr += 1) {
      for (let dc = -4; dc <= 4; dc += 1) {
        const dist = Math.max(Math.abs(dr), Math.abs(dc))
        setFunc(cr + dr, cc + dc, dist !== 2 && dist !== 4)
      }
    }
  }
  drawFinder(3, 3)
  drawFinder(3, size - 4)
  drawFinder(size - 4, 3)

  // Alignment patterns
  const centers = ALIGNMENT_CENTERS[version]
  for (const r of centers) {
    for (const c of centers) {
      if (
        (r === 6 && c === 6) ||
        (r === 6 && c === size - 7) ||
        (r === size - 7 && c === 6)
      ) {
        continue
      }
      for (let dr = -2; dr <= 2; dr += 1) {
        for (let dc = -2; dc <= 2; dc += 1) {
          setFunc(r + dr, c + dc, Math.max(Math.abs(dr), Math.abs(dc)) !== 1)
        }
      }
    }
  }

  // Reserve format info cells & dark module
  for (let i = 0; i <= 8; i += 1) {
    if (i !== 6) {
      setFunc(8, i, false)
      setFunc(i, 8, false)
    }
  }
  for (let i = 0; i < 8; i += 1) {
    setFunc(8, size - 1 - i, false)
    setFunc(size - 1 - i, 8, false)
  }
  setFunc(size - 8, 8, true)

  // Version info for Version >= 7
  if (version >= 7) {
    const bits = bchVersionBits(version)
    for (let i = 0; i < 18; i += 1) {
      const dark = ((bits >>> i) & 1) === 1
      const a = size - 11 + (i % 3)
      const b = Math.floor(i / 3)
      setFunc(a, b, dark)
      setFunc(b, a, dark)
    }
  }

  return { modules, isFunc }
}

function placeDataBits(modules: boolean[][], isFunc: boolean[][], codewords: Uint8Array): void {
  const size = modules.length
  let bitIndex = 0
  const totalBits = codewords.length * 8
  for (let right = size - 1; right >= 1; right -= 2) {
    if (right === 6) right = 5
    const upward = ((right + 1) & 2) === 0
    for (let vert = 0; vert < size; vert += 1) {
      const r = upward ? size - 1 - vert : vert
      for (let j = 0; j < 2; j += 1) {
        const c = right - j
        if (isFunc[r][c]) continue
        let dark = false
        if (bitIndex < totalBits) {
          dark = ((codewords[bitIndex >>> 3] >>> (7 - (bitIndex & 7))) & 1) === 1
        }
        modules[r][c] = dark
        bitIndex += 1
      }
    }
  }
}

function maskBit(mask: number, r: number, c: number): boolean {
  switch (mask) {
    case 0: return (r + c) % 2 === 0
    case 1: return r % 2 === 0
    case 2: return c % 3 === 0
    case 3: return (r + c) % 3 === 0
    case 4: return (Math.floor(r / 2) + Math.floor(c / 3)) % 2 === 0
    case 5: return ((r * c) % 2) + ((r * c) % 3) === 0
    case 6: return (((r * c) % 2) + ((r * c) % 3)) % 2 === 0
    case 7: return (((r + c) % 2) + ((r * c) % 3)) % 2 === 0
    default: return false
  }
}

function writeFormatInfo(modules: boolean[][], mask: number): void {
  const size = modules.length
  const bits = bchFormatBits(mask)
  for (let i = 0; i <= 5; i += 1) modules[i][8] = ((bits >>> i) & 1) === 1
  modules[7][8] = ((bits >>> 6) & 1) === 1
  modules[8][8] = ((bits >>> 7) & 1) === 1
  modules[8][7] = ((bits >>> 8) & 1) === 1
  for (let i = 9; i < 15; i += 1) modules[8][14 - i] = ((bits >>> i) & 1) === 1

  for (let i = 0; i < 8; i += 1) modules[8][size - 1 - i] = ((bits >>> i) & 1) === 1
  for (let i = 8; i < 15; i += 1) modules[size - 15 + i][8] = ((bits >>> i) & 1) === 1
  modules[size - 8][8] = true
}

function computePenalty(modules: boolean[][]): number {
  const size = modules.length
  let penalty = 0
  let darkCount = 0

  for (let r = 0; r < size; r += 1) {
    let runColor = modules[r][0]
    let runLen = 1
    for (let c = 1; c < size; c += 1) {
      if (modules[r][c] === runColor) {
        runLen += 1
        if (runLen === 5) penalty += 3
        else if (runLen > 5) penalty += 1
      } else {
        runColor = modules[r][c]
        runLen = 1
      }
    }
    for (let c = 0; c < size; c += 1) {
      if (modules[r][c]) darkCount += 1
      if (r < size - 1 && c < size - 1) {
        const cur = modules[r][c]
        if (cur === modules[r][c + 1] && cur === modules[r + 1][c] && cur === modules[r + 1][c + 1]) {
          penalty += 3
        }
      }
    }
  }

  for (let c = 0; c < size; c += 1) {
    let runColor = modules[0][c]
    let runLen = 1
    for (let r = 1; r < size; r += 1) {
      if (modules[r][c] === runColor) {
        runLen += 1
        if (runLen === 5) penalty += 3
        else if (runLen > 5) penalty += 1
      } else {
        runColor = modules[r][c]
        runLen = 1
      }
    }
  }

  const ratioDelta = Math.abs(Math.floor((darkCount * 100) / (size * size)) - 50)
  penalty += Math.floor(ratioDelta / 5) * 10
  return penalty
}

/** Encode UTF-8 text into a boolean QR matrix (true = dark module), or null if too long. */
export function encodeQrMatrix(text: string): boolean[][] | null {
  const bytes = Buffer.from(text, 'utf8')
  const version = selectVersion(bytes.length)
  if (version < 0) return null

  const data = encodeDataCodewords(bytes, version)
  const codewords = interleaveBlocks(data, version)
  const { modules: base, isFunc } = drawFunctionPatterns(version)
  placeDataBits(base, isFunc, codewords)

  let bestMatrix: boolean[][] | null = null
  let bestPenalty = Number.POSITIVE_INFINITY
  const size = base.length

  for (let mask = 0; mask < 8; mask += 1) {
    const candidate = base.map((row, r) =>
      row.map((val, c) => (!isFunc[r][c] && maskBit(mask, r, c) ? !val : val)),
    )
    writeFormatInfo(candidate, mask)
    const score = computePenalty(candidate)
    if (score < bestPenalty) {
      bestPenalty = score
      bestMatrix = candidate
    }
  }
  return bestMatrix
}

/**
 * Render a QR code using Unicode half-block characters (`▀`, `▄`, `█`, ` `)
 * so each terminal row packs 2 QR rows and stays ANSI-free.
 *
 * `invert = true` (default) renders light modules + quiet zone as filled blocks
 * so dark terminals show a high-contrast white quiet zone with dark data modules.
 */
export function renderQrUnicode(
  text: string,
  options: { invert?: boolean; quietZone?: number } = {},
): string | null {
  const matrix = encodeQrMatrix(text)
  if (!matrix) return null
  const invert = options.invert ?? true
  const quiet = Math.max(1, options.quietZone ?? 2)
  const size = matrix.length
  const total = size + quiet * 2

  const pixel = (r: number, c: number): boolean => {
    const mr = r - quiet
    const mc = c - quiet
    const dark = mr >= 0 && mr < size && mc >= 0 && mc < size ? matrix[mr][mc] : false
    return invert ? !dark : dark
  }

  const lines: string[] = []
  for (let r = 0; r < total; r += 2) {
    let row = ''
    for (let c = 0; c < total; c += 1) {
      const top = pixel(r, c)
      const bottom = r + 1 < total ? pixel(r + 1, c) : invert
      if (top && bottom) row += '█'
      else if (top) row += '▀'
      else if (bottom) row += '▄'
      else row += ' '
    }
    lines.push(row)
  }
  return lines.join('\n')
}
