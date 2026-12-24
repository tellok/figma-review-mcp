package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/binary"
	"hash"
	"math/bits"
)

const (
	wyp0 uint64 = 0xa0761d6478bd642f
	wyp1 uint64 = 0xe7037ed1a0b428db
	wyp2 uint64 = 0x8ebc6af09c88c6e3
	wyp3 uint64 = 0x589965cc75374cc3
)

var safeStrChar [256]bool
var braceOrQuote [256]bool

func init() {
	for c := 0x20; c < 0x80; c++ {
		if c != '"' && c != '\\' {
			safeStrChar[c] = true
		}
	}
	braceOrQuote['"'] = true
	braceOrQuote['{'] = true
	braceOrQuote['}'] = true
}

func wymix(a, b uint64) uint64 {
	hi, lo := bits.Mul64(a, b)
	return hi ^ lo
}

func wyread8(b []byte) uint64 { return binary.LittleEndian.Uint64(b) }
func wyread4(b []byte) uint64 { return uint64(binary.LittleEndian.Uint32(b)) }

type wy128 struct {
	s0, s1 uint64
	total  uint64
	tail   [32]byte
	ntail  int
}

func (w *wy128) Reset() {
	w.s0 = 0x2d358dccaa6c78a5
	w.s1 = 0x8bb84b93962eacc9
	w.total = 0
	w.ntail = 0
}

func (w *wy128) Write(p []byte) {
	n := len(p)
	if n == 0 {
		return
	}
	w.total += uint64(n)
	if w.ntail > 0 {
		cp := copy(w.tail[w.ntail:], p)
		w.ntail += cp
		p = p[cp:]
		if w.ntail == 32 {
			b := w.tail[:]
			w.s0 = wymix(wyread8(b[0:8])^wyp1, wyread8(b[8:16])^w.s0)
			w.s1 = wymix(wyread8(b[16:24])^wyp2, wyread8(b[24:32])^w.s1)
			w.ntail = 0
		}
	}
	for len(p) >= 32 {
		w.s0 = wymix(wyread8(p[0:8])^wyp1, wyread8(p[8:16])^w.s0)
		w.s1 = wymix(wyread8(p[16:24])^wyp2, wyread8(p[24:32])^w.s1)
		p = p[32:]
	}
	if len(p) > 0 {
		w.ntail = copy(w.tail[:], p)
	}
}

func (w *wy128) WriteByte1(b byte) {
	w.total++
	w.tail[w.ntail] = b
	w.ntail++
	if w.ntail == 32 {
		tb := w.tail[:]
		w.s0 = wymix(wyread8(tb[0:8])^wyp1, wyread8(tb[8:16])^w.s0)
		w.s1 = wymix(wyread8(tb[16:24])^wyp2, wyread8(tb[24:32])^w.s1)
		w.ntail = 0
	}
}

func (w *wy128) Sum128() (uint64, uint64) {
	s0, s1 := w.s0, w.s1
	rem := w.tail[:w.ntail]
	for len(rem) >= 16 {
		s0 = wymix(wyread8(rem[0:8])^wyp1, wyread8(rem[8:16])^s0)
		s1 = wymix(wyread8(rem[8:16])^wyp2, wyread8(rem[0:8])^s1)
		rem = rem[16:]
	}
	var a, b uint64
	switch len(rem) {
	case 0:
	case 1, 2, 3:
		a = (uint64(rem[0]) << 16) | (uint64(rem[len(rem)>>1]) << 8) | uint64(rem[len(rem)-1])
	case 4, 5, 6, 7:
		a = wyread4(rem[0:4])
		b = wyread4(rem[len(rem)-4:])
	default:
		a = wyread8(rem[0:8])
		b = wyread8(rem[len(rem)-8:])
	}
	h0 := wymix(a^wyp1^s0, b^wyp0^w.total)
	h1 := wymix(b^wyp2^s1, a^wyp3^(w.total^s0))
	h0 = wymix(h0^wyp0, h1^wyp1)
	h1 = wymix(h1^wyp2, h0^wyp3)
	return h0, h1
}

func wyHash128Bytes(p []byte) (uint64, uint64) {
	n := uint64(len(p))
	var s0 uint64 = 0x2d358dccaa6c78a5
	var s1 uint64 = 0x8bb84b93962eacc9
	for len(p) >= 32 {
		s0 = wymix(wyread8(p[0:8])^wyp1, wyread8(p[8:16])^s0)
		s1 = wymix(wyread8(p[16:24])^wyp2, wyread8(p[24:32])^s1)
		p = p[32:]
	}
	for len(p) >= 16 {
		s0 = wymix(wyread8(p[0:8])^wyp1, wyread8(p[8:16])^s0)
		s1 = wymix(wyread8(p[8:16])^wyp2, wyread8(p[0:8])^s1)
		p = p[16:]
	}
	var a, b uint64
	switch len(p) {
	case 0:
	case 1, 2, 3:
		a = (uint64(p[0]) << 16) | (uint64(p[len(p)>>1]) << 8) | uint64(p[len(p)-1])
	case 4, 5, 6, 7:
		a = wyread4(p[0:4])
		b = wyread4(p[len(p)-4:])
	default:
		a = wyread8(p[0:8])
		b = wyread8(p[len(p)-8:])
	}
	h0 := wymix(a^wyp1^s0, b^wyp0^n)
	h1 := wymix(b^wyp2^s1, a^wyp3^(n^s0))
	h0 = wymix(h0^wyp0, h1^wyp1)
	h1 = wymix(h1^wyp2, h0^wyp3)
	return h0, h1
}

// nodeHasher computes either:
//   - legacy wire-order SHA-256 (when useSHA is true), or
//   - key-order-independent & whitespace-independent 128-bit wyhash (default).
type nodeHasher struct {
	useSHA bool
	sha    hash.Hash
	buf    []byte

	// Per-field hasher + commutative accumulator for order-independent 128-bit mode
	field      wy128
	acc0, acc1 uint64
	fieldCount uint64
}

func (h *nodeHasher) Init(useSHA bool) {
	h.useSHA = useSHA
	if useSHA {
		h.sha = sha256.New()
		if cap(h.buf) < 4096 {
			h.buf = make([]byte, 0, 8192)
		}
	}
}

func (h *nodeHasher) Reset() {
	if h.useSHA {
		h.buf = h.buf[:0]
		h.sha.Reset()
		return
	}
	h.acc0 = 0
	h.acc1 = 0
	h.fieldCount = 0
}

func (h *nodeHasher) flushSHA() {
	if len(h.buf) == 0 {
		return
	}
	h.sha.Write(h.buf)
	h.buf = h.buf[:0]
}

func (h *nodeHasher) BeginField(k []byte) {
	var l [8]byte
	binary.LittleEndian.PutUint64(l[:], uint64(len(k)))
	if h.useSHA {
		h.buf = append(h.buf, l[:]...)
		h.buf = append(h.buf, k...)
		if len(h.buf) > 4096 {
			h.flushSHA()
		}
		return
	}
	h.field.Reset()
	h.field.Write(l[:])
	h.field.Write(k)
	h.field.WriteByte1(0)
}

func (h *nodeHasher) Write(p []byte) {
	if h.useSHA {
		if len(p) > 4096 {
			h.flushSHA()
			h.sha.Write(p)
			return
		}
		h.buf = append(h.buf, p...)
		if len(h.buf) > 4096 {
			h.flushSHA()
		}
		return
	}
	h.field.Write(p)
}

func (h *nodeHasher) EndField() {
	if h.useSHA {
		h.buf = append(h.buf, 0)
		if len(h.buf) > 4096 {
			h.flushSHA()
		}
		return
	}
	f0, f1 := h.field.Sum128()
	h.acc0 += wymix(f0^wyp0, f1^wyp1)
	h.acc1 ^= wymix(f1^wyp2, f0^wyp3)
	h.fieldCount++
}

// AddFieldHash directly folds a (key, 128-bit value hash) pair into the commutative accumulator.
func (h *nodeHasher) AddFieldHash(k []byte, v0, v1 uint64) {
	k0, k1 := wyHash128Bytes(k)
	h.AddFieldHashHashed(k0, k1, v0, v1)
}

// AddFieldHashHashed folds a pre-hashed (k0, k1, v0, v1) pair into the commutative accumulator.
func (h *nodeHasher) AddFieldHashHashed(k0, k1, v0, v1 uint64) {
	f0 := wymix(k0^v0^wyp0, k1^v1^wyp1)
	f1 := wymix(k1^v0^wyp2, k0^v1^wyp3)
	h.acc0 += f0
	h.acc1 ^= f1
	h.fieldCount++
}

func (h *nodeHasher) Sum(dst []byte) []byte {
	if h.useSHA {
		h.flushSHA()
		return h.sha.Sum(dst[:0])
	}
	h0 := wymix(h.acc0^wyp0, h.acc1^h.fieldCount^wyp1)
	h1 := wymix(h.acc1^wyp2, h.acc0^(h.fieldCount*wyp3))
	var out [16]byte
	binary.LittleEndian.PutUint64(out[0:8], h0)
	binary.LittleEndian.PutUint64(out[8:16], h1)
	return append(dst[:0], out[:]...)
}

func hashBytesFast(s []byte) uint64 {
	h := uint64(14695981039346656037)
	for i := 0; i < len(s); i++ {
		h ^= uint64(s[i])
		h *= 1099511628211
	}
	return h
}

func hashStringFast(s string) uint64 {
	h := uint64(14695981039346656037)
	for i := 0; i < len(s); i++ {
		h ^= uint64(s[i])
		h *= 1099511628211
	}
	return h
}

// dupSet provides zero-alloc duplicate-key detection for objects up to 32 keys.
const dupSlots = 64

type dupSet struct {
	count int
	used  [dupSlots]uint32
	gen   uint32
	hash  [dupSlots]uint64
	koff  [dupSlots]uint32
	klen  [dupSlots]uint32
	kslic [dupSlots][]byte
	arena []byte
	spill map[string]struct{}
}

func (d *dupSet) Reset() {
	d.count = 0
	d.gen++
	if d.gen == 0 {
		clear(d.used[:])
		d.gen = 1
	}
	d.arena = d.arena[:0]
	if d.spill != nil {
		clear(d.spill)
		d.spill = nil
	}
}

func (d *dupSet) InsertSlice(k []byte) bool {
	return d.InsertSliceHashed(k, hashBytesFast(k))
}

func (d *dupSet) InsertSliceHashed(k []byte, h uint64) bool {
	if d.spill != nil {
		ks := string(k)
		if _, ok := d.spill[ks]; ok {
			return false
		}
		d.spill[ks] = struct{}{}
		return true
	}
	idx := h & (dupSlots - 1)
	gen := d.gen
	for {
		if d.used[idx] != gen {
			if d.count >= 32 {
				d.spill = make(map[string]struct{}, 64)
				for i := 0; i < dupSlots; i++ {
					if d.used[i] == gen {
						d.spill[string(d.kslic[i])] = struct{}{}
					}
				}
				d.spill[string(k)] = struct{}{}
				return true
			}
			d.used[idx] = gen
			d.hash[idx] = h
			d.kslic[idx] = k
			d.count++
			return true
		}
		if d.hash[idx] == h && bytes.Equal(d.kslic[idx], k) {
			return false
		}
		idx = (idx + 1) & (dupSlots - 1)
	}
}

func (d *dupSet) InsertBytes(k []byte) bool {
	return d.InsertBytesHashed(k, hashBytesFast(k))
}

func (d *dupSet) InsertBytesHashed(k []byte, h uint64) bool {
	if d.spill != nil {
		ks := string(k)
		if _, ok := d.spill[ks]; ok {
			return false
		}
		d.spill[ks] = struct{}{}
		return true
	}
	idx := h & (dupSlots - 1)
	gen := d.gen
	for {
		if d.used[idx] != gen {
			if d.count >= 32 {
				d.spill = make(map[string]struct{}, 64)
				for i := 0; i < dupSlots; i++ {
					if d.used[i] == gen {
						d.spill[string(d.arena[d.koff[i]:d.koff[i]+d.klen[i]])] = struct{}{}
					}
				}
				d.spill[string(k)] = struct{}{}
				return true
			}
			d.used[idx] = gen
			d.hash[idx] = h
			d.koff[idx] = uint32(len(d.arena))
			d.klen[idx] = uint32(len(k))
			d.arena = append(d.arena, k...)
			d.count++
			return true
		}
		if d.hash[idx] == h && int(d.klen[idx]) == len(k) && bytes.Equal(d.arena[d.koff[idx]:d.koff[idx]+d.klen[idx]], k) {
			return false
		}
		idx = (idx + 1) & (dupSlots - 1)
	}
}
