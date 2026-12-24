// High-speed streaming Figma JSON scanner, binary/SQLite indexer, diff, filter, aggregator, and serve daemon.
// Pure Go standard library (CGO_ENABLED=0), zero external dependencies, bounded memory.
package main

import (
	"bufio"
	"bytes"
	"compress/gzip"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"hash"
	"io"
	"math"
	"math/bits"
	"os"
	"path/filepath"
	"runtime"
	"sort"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"unicode/utf16"
	"unicode/utf8"
)

// ============================================================================
// Section 1: Fast deterministic 128-bit hash (wyhash128) + optional SHA-256
// ============================================================================

const (
	wyp0 uint64 = 0xa0761d6478bd642f
	wyp1 uint64 = 0xe7037ed1a0b428db
	wyp2 uint64 = 0x8ebc6af09c88c6e3
	wyp3 uint64 = 0x589965cc75374cc3
)

var safeStrChar [256]bool

func init() {
	for c := 0x20; c < 0x80; c++ {
		if c != '"' && c != '\\' {
			safeStrChar[c] = true
		}
	}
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

func (w *wy128) Sum16(dst *[16]byte) {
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
	binary.LittleEndian.PutUint64(dst[0:8], h0)
	binary.LittleEndian.PutUint64(dst[8:16], h1)
}

type nodeHasher struct {
	useSHA bool
	sha    hash.Hash
	wy     wy128
	buf    []byte
}

func (h *nodeHasher) Init(useSHA bool) {
	h.useSHA = useSHA
	if useSHA {
		h.sha = sha256.New()
	}
	if cap(h.buf) < 4096 {
		h.buf = make([]byte, 0, 8192)
	}
}

func (h *nodeHasher) Reset() {
	h.buf = h.buf[:0]
	if h.useSHA {
		h.sha.Reset()
	} else {
		h.wy.Reset()
	}
}

func (h *nodeHasher) flush() {
	if len(h.buf) == 0 {
		return
	}
	if h.useSHA {
		h.sha.Write(h.buf)
	} else {
		h.wy.Write(h.buf)
	}
	h.buf = h.buf[:0]
}

func (h *nodeHasher) Write(p []byte) {
	if len(p) > 4096 {
		h.flush()
		if h.useSHA {
			h.sha.Write(p)
		} else {
			h.wy.Write(p)
		}
		return
	}
	h.buf = append(h.buf, p...)
	if len(h.buf) > 4096 {
		h.flush()
	}
}

func (h *nodeHasher) WriteKey(k []byte) {
	var l [8]byte
	binary.LittleEndian.PutUint64(l[:], uint64(len(k)))
	h.buf = append(h.buf, l[:]...)
	h.buf = append(h.buf, k...)
	if len(h.buf) > 4096 {
		h.flush()
	}
}

func (h *nodeHasher) PutByte(b byte) {
	h.buf = append(h.buf, b)
	if len(h.buf) > 4096 {
		h.flush()
	}
}

func (h *nodeHasher) Sum(dst []byte) []byte {
	h.flush()
	if h.useSHA {
		return h.sha.Sum(dst[:0])
	}
	var out [16]byte
	h.wy.Sum16(&out)
	return append(dst[:0], out[:]...)
}

// ============================================================================
// Section 2: Zero-alloc byte-arena duplicate-key detector
// ============================================================================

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

func (d *dupSet) InsertSlice(k []byte) bool {
	if d.spill != nil {
		ks := string(k)
		if _, ok := d.spill[ks]; ok {
			return false
		}
		d.spill[ks] = struct{}{}
		return true
	}
	h := hashBytesFast(k)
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
	if d.spill != nil {
		ks := string(k)
		if _, ok := d.spill[ks]; ok {
			return false
		}
		d.spill[ks] = struct{}{}
		return true
	}
	h := hashBytesFast(k)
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

// ============================================================================
// Section 3: Compact Binary Index (index.idx & delta.idx) + Bounded LRU Cache
// ============================================================================

const (
	idxMagic   = "FGIDX001"
	deltaMagic = "FGDLT001"
	nullChild  = uint32(0xFFFFFFFF)
)

type NodeRec struct {
	Pos          uint32
	EndPos       uint32
	Parent       uint32
	IDOff        uint32
	IDLen        uint32
	NameOff      uint32
	NameLen      uint32
	KindOff      uint32
	KindLen      uint32
	ChildOff     uint32
	ChildLen     uint32 // nullChild if NULL
	Start        int64
	PrefixEnd    int64
	SuffixStart  int64
	Stop         int64
	SubtreeDepth uint16
	Hash         [32]byte
}

type SpanRec struct {
	Pos        uint32
	EndPos     uint32
	BasePos    uint32
	BaseEnd    uint32
	Shift      int64
	RootParent uint32
}

type ShiftRec struct {
	Pos   uint32
	Delta int64
}

type ChangeBaseRec struct {
	ID      string
	Pos     uint32 // 0 if removed
	BasePos uint32 // 0 if added
	Moved   bool
}

type BinaryIndex struct {
	HashLen      int
	Version      string
	LastModified string
	Nodes        []NodeRec // 0-indexed: Nodes[pos-1] has Pos == pos
	Strings      []byte
	Children     []byte
	HTMask       uint32
	HTPos        []uint32
	HTHash       []uint64
}

func (b *BinaryIndex) IDStr(n *NodeRec) string   { return string(b.Strings[n.IDOff : n.IDOff+n.IDLen]) }
func (b *BinaryIndex) IDBytes(n *NodeRec) []byte { return b.Strings[n.IDOff : n.IDOff+n.IDLen] }
func (b *BinaryIndex) NameStr(n *NodeRec) string {
	return string(b.Strings[n.NameOff : n.NameOff+n.NameLen])
}
func (b *BinaryIndex) KindStr(n *NodeRec) string {
	return string(b.Strings[n.KindOff : n.KindOff+n.KindLen])
}
func (b *BinaryIndex) ChildBytes(n *NodeRec) []byte {
	if n.ChildLen == nullChild {
		return nil
	}
	return b.Children[n.ChildOff : n.ChildOff+n.ChildLen]
}

func (b *BinaryIndex) BuildHT() {
	sz := uint32(16)
	need := uint32(len(b.Nodes))*2 + 1
	for sz < need {
		sz <<= 1
	}
	b.HTMask = sz - 1
	b.HTPos = make([]uint32, sz)
	b.HTHash = make([]uint64, sz)
	for i := range b.Nodes {
		id := b.IDBytes(&b.Nodes[i])
		h := hashBytesFast(id)
		slot := uint32(h) & b.HTMask
		for b.HTPos[slot] != 0 {
			slot = (slot + 1) & b.HTMask
		}
		b.HTPos[slot] = b.Nodes[i].Pos
		b.HTHash[slot] = h
	}
}

func (b *BinaryIndex) LookupIDBytes(id []byte) *NodeRec {
	if len(b.HTPos) == 0 {
		return nil
	}
	h := hashBytesFast(id)
	slot := uint32(h) & b.HTMask
	for {
		pos := b.HTPos[slot]
		if pos == 0 {
			return nil
		}
		if b.HTHash[slot] == h {
			n := &b.Nodes[pos-1]
			if bytes.Equal(b.Strings[n.IDOff:n.IDOff+n.IDLen], id) {
				return n
			}
		}
		slot = (slot + 1) & b.HTMask
	}
}

func (b *BinaryIndex) LookupID(id string) *NodeRec {
	if len(b.HTPos) == 0 {
		return nil
	}
	h := hashStringFast(id)
	slot := uint32(h) & b.HTMask
	for {
		pos := b.HTPos[slot]
		if pos == 0 {
			return nil
		}
		if b.HTHash[slot] == h {
			n := &b.Nodes[pos-1]
			if int(n.IDLen) == len(id) && string(b.Strings[n.IDOff:n.IDOff+n.IDLen]) == id {
				return n
			}
		}
		slot = (slot + 1) & b.HTMask
	}
}

func (b *BinaryIndex) WriteFile(path string) error {
	f, err := os.Create(path)
	if err != nil {
		return err
	}
	defer f.Close()
	bw := bufio.NewWriterSize(f, 256<<10)

	var hdr [64]byte
	copy(hdr[0:8], idxMagic)
	binary.LittleEndian.PutUint32(hdr[8:12], uint32(b.HashLen))
	binary.LittleEndian.PutUint32(hdr[12:16], uint32(len(b.Nodes)))
	binary.LittleEndian.PutUint32(hdr[16:20], uint32(len(b.HTPos)))
	binary.LittleEndian.PutUint64(hdr[24:32], uint64(len(b.Strings)))
	binary.LittleEndian.PutUint64(hdr[32:40], uint64(len(b.Children)))
	binary.LittleEndian.PutUint32(hdr[40:44], uint32(len(b.Version)))
	binary.LittleEndian.PutUint32(hdr[44:48], uint32(len(b.LastModified)))
	if _, err := bw.Write(hdr[:]); err != nil {
		return err
	}
	if _, err := bw.WriteString(b.Version); err != nil {
		return err
	}
	if _, err := bw.WriteString(b.LastModified); err != nil {
		return err
	}
	recSize := 78 + b.HashLen
	var rbuf [128]byte
	for i := range b.Nodes {
		n := &b.Nodes[i]
		binary.LittleEndian.PutUint32(rbuf[0:4], n.Pos)
		binary.LittleEndian.PutUint32(rbuf[4:8], n.EndPos)
		binary.LittleEndian.PutUint32(rbuf[8:12], n.Parent)
		binary.LittleEndian.PutUint32(rbuf[12:16], n.IDOff)
		binary.LittleEndian.PutUint32(rbuf[16:20], n.IDLen)
		binary.LittleEndian.PutUint32(rbuf[20:24], n.NameOff)
		binary.LittleEndian.PutUint32(rbuf[24:28], n.NameLen)
		binary.LittleEndian.PutUint32(rbuf[28:32], n.KindOff)
		binary.LittleEndian.PutUint32(rbuf[32:36], n.KindLen)
		binary.LittleEndian.PutUint32(rbuf[36:40], n.ChildOff)
		binary.LittleEndian.PutUint32(rbuf[40:44], n.ChildLen)
		binary.LittleEndian.PutUint64(rbuf[44:52], uint64(n.Start))
		binary.LittleEndian.PutUint64(rbuf[52:60], uint64(n.PrefixEnd))
		binary.LittleEndian.PutUint64(rbuf[60:68], uint64(n.SuffixStart))
		binary.LittleEndian.PutUint64(rbuf[68:76], uint64(n.Stop))
		binary.LittleEndian.PutUint16(rbuf[76:78], n.SubtreeDepth)
		copy(rbuf[78:recSize], n.Hash[:b.HashLen])
		if _, err := bw.Write(rbuf[:recSize]); err != nil {
			return err
		}
	}
	if _, err := bw.Write(b.Strings); err != nil {
		return err
	}
	if _, err := bw.Write(b.Children); err != nil {
		return err
	}
	var hbuf [12]byte
	for i := range b.HTPos {
		binary.LittleEndian.PutUint32(hbuf[0:4], b.HTPos[i])
		binary.LittleEndian.PutUint64(hbuf[4:12], b.HTHash[i])
		if _, err := bw.Write(hbuf[:]); err != nil {
			return err
		}
	}
	return bw.Flush()
}

func ReadBinaryIndex(path string) (*BinaryIndex, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	if len(data) < 64 || string(data[0:8]) != idxMagic {
		return nil, errors.New("invalid index.idx")
	}
	b := &BinaryIndex{HashLen: int(binary.LittleEndian.Uint32(data[8:12]))}
	nCount := int(binary.LittleEndian.Uint32(data[12:16]))
	htCount := int(binary.LittleEndian.Uint32(data[16:20]))
	strLen := int(binary.LittleEndian.Uint64(data[24:32]))
	childLen := int(binary.LittleEndian.Uint64(data[32:40]))
	verLen := int(binary.LittleEndian.Uint32(data[40:44]))
	lmLen := int(binary.LittleEndian.Uint32(data[44:48]))

	off := 64
	if off+verLen+lmLen > len(data) {
		return nil, errors.New("truncated index.idx")
	}
	b.Version = string(data[off : off+verLen])
	off += verLen
	b.LastModified = string(data[off : off+lmLen])
	off += lmLen

	recSize := 78 + b.HashLen
	if off+nCount*recSize+strLen+childLen+htCount*12 > len(data) {
		return nil, errors.New("truncated index.idx body")
	}
	b.Nodes = make([]NodeRec, nCount)
	for i := 0; i < nCount; i++ {
		r := data[off : off+recSize]
		n := &b.Nodes[i]
		n.Pos = binary.LittleEndian.Uint32(r[0:4])
		n.EndPos = binary.LittleEndian.Uint32(r[4:8])
		n.Parent = binary.LittleEndian.Uint32(r[8:12])
		n.IDOff = binary.LittleEndian.Uint32(r[12:16])
		n.IDLen = binary.LittleEndian.Uint32(r[16:20])
		n.NameOff = binary.LittleEndian.Uint32(r[20:24])
		n.NameLen = binary.LittleEndian.Uint32(r[24:28])
		n.KindOff = binary.LittleEndian.Uint32(r[28:32])
		n.KindLen = binary.LittleEndian.Uint32(r[32:36])
		n.ChildOff = binary.LittleEndian.Uint32(r[36:40])
		n.ChildLen = binary.LittleEndian.Uint32(r[40:44])
		n.Start = int64(binary.LittleEndian.Uint64(r[44:52]))
		n.PrefixEnd = int64(binary.LittleEndian.Uint64(r[52:60]))
		n.SuffixStart = int64(binary.LittleEndian.Uint64(r[60:68]))
		n.Stop = int64(binary.LittleEndian.Uint64(r[68:76]))
		n.SubtreeDepth = binary.LittleEndian.Uint16(r[76:78])
		copy(n.Hash[:b.HashLen], r[78:recSize])
		off += recSize
	}
	b.Strings = data[off : off+strLen]
	off += strLen
	b.Children = data[off : off+childLen]
	off += childLen
	b.HTPos = make([]uint32, htCount)
	b.HTHash = make([]uint64, htCount)
	if htCount > 0 {
		b.HTMask = uint32(htCount - 1)
	}
	for i := 0; i < htCount; i++ {
		b.HTPos[i] = binary.LittleEndian.Uint32(data[off : off+4])
		b.HTHash[i] = binary.LittleEndian.Uint64(data[off+4 : off+12])
		off += 12
	}
	return b, nil
}

type DeltaIndex struct {
	Mode            uint32 // 1 = sparse, 2 = structural
	HashLen         int
	NodeCount       uint32
	Overrides       []NodeRec
	Strings         []byte
	Children        []byte
	Shifts          []ShiftRec
	Spans           []SpanRec
	ChangesFromBase []ChangeBaseRec
	byPos           map[uint32]int
	byID            map[string]int
	spansByBas      []int
}

func (d *DeltaIndex) InitLookups() {
	d.byPos = make(map[uint32]int, len(d.Overrides))
	d.byID = make(map[string]int, len(d.Overrides))
	for i := range d.Overrides {
		n := &d.Overrides[i]
		d.byPos[n.Pos] = i
		d.byID[string(d.Strings[n.IDOff:n.IDOff+n.IDLen])] = i
	}
	if len(d.Spans) > 0 {
		d.spansByBas = make([]int, len(d.Spans))
		for i := range d.Spans {
			d.spansByBas[i] = i
		}
		sort.Slice(d.spansByBas, func(i, j int) bool {
			return d.Spans[d.spansByBas[i]].BasePos < d.Spans[d.spansByBas[j]].BasePos
		})
	}
}

func (d *DeltaIndex) WriteFile(path string) error {
	f, err := os.Create(path)
	if err != nil {
		return err
	}
	defer f.Close()
	bw := bufio.NewWriterSize(f, 64<<10)

	var hdr [64]byte
	copy(hdr[0:8], deltaMagic)
	binary.LittleEndian.PutUint32(hdr[8:12], d.Mode)
	binary.LittleEndian.PutUint32(hdr[12:16], uint32(d.HashLen))
	binary.LittleEndian.PutUint32(hdr[16:20], d.NodeCount)
	binary.LittleEndian.PutUint32(hdr[20:24], uint32(len(d.Overrides)))
	binary.LittleEndian.PutUint32(hdr[24:28], uint32(len(d.Shifts)))
	binary.LittleEndian.PutUint32(hdr[28:32], uint32(len(d.Spans)))
	binary.LittleEndian.PutUint32(hdr[32:36], uint32(len(d.ChangesFromBase)))
	binary.LittleEndian.PutUint64(hdr[40:48], uint64(len(d.Strings)))
	binary.LittleEndian.PutUint64(hdr[48:56], uint64(len(d.Children)))
	if _, err := bw.Write(hdr[:]); err != nil {
		return err
	}

	recSize := 78 + d.HashLen
	var rbuf [128]byte
	for i := range d.Overrides {
		n := &d.Overrides[i]
		binary.LittleEndian.PutUint32(rbuf[0:4], n.Pos)
		binary.LittleEndian.PutUint32(rbuf[4:8], n.EndPos)
		binary.LittleEndian.PutUint32(rbuf[8:12], n.Parent)
		binary.LittleEndian.PutUint32(rbuf[12:16], n.IDOff)
		binary.LittleEndian.PutUint32(rbuf[16:20], n.IDLen)
		binary.LittleEndian.PutUint32(rbuf[20:24], n.NameOff)
		binary.LittleEndian.PutUint32(rbuf[24:28], n.NameLen)
		binary.LittleEndian.PutUint32(rbuf[28:32], n.KindOff)
		binary.LittleEndian.PutUint32(rbuf[32:36], n.KindLen)
		binary.LittleEndian.PutUint32(rbuf[36:40], n.ChildOff)
		binary.LittleEndian.PutUint32(rbuf[40:44], n.ChildLen)
		binary.LittleEndian.PutUint64(rbuf[44:52], uint64(n.Start))
		binary.LittleEndian.PutUint64(rbuf[52:60], uint64(n.PrefixEnd))
		binary.LittleEndian.PutUint64(rbuf[60:68], uint64(n.SuffixStart))
		binary.LittleEndian.PutUint64(rbuf[68:76], uint64(n.Stop))
		binary.LittleEndian.PutUint16(rbuf[76:78], n.SubtreeDepth)
		copy(rbuf[78:recSize], n.Hash[:d.HashLen])
		if _, err := bw.Write(rbuf[:recSize]); err != nil {
			return err
		}
	}
	if _, err := bw.Write(d.Strings); err != nil {
		return err
	}
	if _, err := bw.Write(d.Children); err != nil {
		return err
	}
	var shbuf [12]byte
	for _, s := range d.Shifts {
		binary.LittleEndian.PutUint32(shbuf[0:4], s.Pos)
		binary.LittleEndian.PutUint64(shbuf[4:12], uint64(s.Delta))
		if _, err := bw.Write(shbuf[:]); err != nil {
			return err
		}
	}
	var spbuf [28]byte
	for _, s := range d.Spans {
		binary.LittleEndian.PutUint32(spbuf[0:4], s.Pos)
		binary.LittleEndian.PutUint32(spbuf[4:8], s.EndPos)
		binary.LittleEndian.PutUint32(spbuf[8:12], s.BasePos)
		binary.LittleEndian.PutUint32(spbuf[12:16], s.BaseEnd)
		binary.LittleEndian.PutUint64(spbuf[16:24], uint64(s.Shift))
		binary.LittleEndian.PutUint32(spbuf[24:28], s.RootParent)
		if _, err := bw.Write(spbuf[:]); err != nil {
			return err
		}
	}
	var cbuf [13]byte
	for _, c := range d.ChangesFromBase {
		binary.LittleEndian.PutUint32(cbuf[0:4], uint32(len(c.ID)))
		binary.LittleEndian.PutUint32(cbuf[4:8], c.Pos)
		binary.LittleEndian.PutUint32(cbuf[8:12], c.BasePos)
		if c.Moved {
			cbuf[12] = 1
		} else {
			cbuf[12] = 0
		}
		if _, err := bw.Write(cbuf[:]); err != nil {
			return err
		}
		if _, err := bw.WriteString(c.ID); err != nil {
			return err
		}
	}
	return bw.Flush()
}

func ReadDeltaIndex(path string) (*DeltaIndex, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	if len(data) < 64 || string(data[0:8]) != deltaMagic {
		return nil, errors.New("invalid delta.idx")
	}
	d := &DeltaIndex{
		Mode:      binary.LittleEndian.Uint32(data[8:12]),
		HashLen:   int(binary.LittleEndian.Uint32(data[12:16])),
		NodeCount: binary.LittleEndian.Uint32(data[16:20]),
	}
	nOv := int(binary.LittleEndian.Uint32(data[20:24]))
	nSh := int(binary.LittleEndian.Uint32(data[24:28]))
	nSp := int(binary.LittleEndian.Uint32(data[28:32]))
	nCh := int(binary.LittleEndian.Uint32(data[32:36]))
	strLen := int(binary.LittleEndian.Uint64(data[40:48]))
	childLen := int(binary.LittleEndian.Uint64(data[48:56]))

	off := 64
	recSize := 78 + d.HashLen
	d.Overrides = make([]NodeRec, nOv)
	for i := 0; i < nOv; i++ {
		r := data[off : off+recSize]
		n := &d.Overrides[i]
		n.Pos = binary.LittleEndian.Uint32(r[0:4])
		n.EndPos = binary.LittleEndian.Uint32(r[4:8])
		n.Parent = binary.LittleEndian.Uint32(r[8:12])
		n.IDOff = binary.LittleEndian.Uint32(r[12:16])
		n.IDLen = binary.LittleEndian.Uint32(r[16:20])
		n.NameOff = binary.LittleEndian.Uint32(r[20:24])
		n.NameLen = binary.LittleEndian.Uint32(r[24:28])
		n.KindOff = binary.LittleEndian.Uint32(r[28:32])
		n.KindLen = binary.LittleEndian.Uint32(r[32:36])
		n.ChildOff = binary.LittleEndian.Uint32(r[36:40])
		n.ChildLen = binary.LittleEndian.Uint32(r[40:44])
		n.Start = int64(binary.LittleEndian.Uint64(r[44:52]))
		n.PrefixEnd = int64(binary.LittleEndian.Uint64(r[52:60]))
		n.SuffixStart = int64(binary.LittleEndian.Uint64(r[60:68]))
		n.Stop = int64(binary.LittleEndian.Uint64(r[68:76]))
		n.SubtreeDepth = binary.LittleEndian.Uint16(r[76:78])
		copy(n.Hash[:d.HashLen], r[78:recSize])
		off += recSize
	}
	d.Strings = data[off : off+strLen]
	off += strLen
	d.Children = data[off : off+childLen]
	off += childLen
	d.Shifts = make([]ShiftRec, nSh)
	for i := 0; i < nSh; i++ {
		d.Shifts[i] = ShiftRec{
			Pos:   binary.LittleEndian.Uint32(data[off : off+4]),
			Delta: int64(binary.LittleEndian.Uint64(data[off+4 : off+12])),
		}
		off += 12
	}
	d.Spans = make([]SpanRec, nSp)
	for i := 0; i < nSp; i++ {
		d.Spans[i] = SpanRec{
			Pos:        binary.LittleEndian.Uint32(data[off : off+4]),
			EndPos:     binary.LittleEndian.Uint32(data[off+4 : off+8]),
			BasePos:    binary.LittleEndian.Uint32(data[off+8 : off+12]),
			BaseEnd:    binary.LittleEndian.Uint32(data[off+12 : off+16]),
			Shift:      int64(binary.LittleEndian.Uint64(data[off+16 : off+24])),
			RootParent: binary.LittleEndian.Uint32(data[off+24 : off+28]),
		}
		off += 28
	}
	d.ChangesFromBase = make([]ChangeBaseRec, nCh)
	for i := 0; i < nCh; i++ {
		idLen := int(binary.LittleEndian.Uint32(data[off : off+4]))
		d.ChangesFromBase[i] = ChangeBaseRec{
			Pos:     binary.LittleEndian.Uint32(data[off+4 : off+8]),
			BasePos: binary.LittleEndian.Uint32(data[off+8 : off+12]),
			Moved:   data[off+12] != 0,
			ID:      string(data[off+13 : off+13+idLen]),
		}
		off += 13 + idLen
	}
	d.InitLookups()
	return d, nil
}

// Bounded inode-keyed LRU cache for serve mode (max 4 full indexes, 16 deltas)
type fileKey struct {
	dev uint64
	ino uint64
	sz  int64
	mt  int64
}

type mmapFile struct {
	f    *os.File
	data []byte
}

func openMmap(path string) (*mmapFile, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	fi, err := f.Stat()
	if err != nil {
		f.Close()
		return nil, err
	}
	sz := fi.Size()
	if sz == 0 {
		return &mmapFile{f: f}, nil
	}
	data, err := syscall.Mmap(int(f.Fd()), 0, int(sz), syscall.PROT_READ, syscall.MAP_SHARED)
	if err != nil {
		return &mmapFile{f: f}, nil
	}
	_ = syscall.Madvise(data, syscall.MADV_SEQUENTIAL)
	return &mmapFile{f: f, data: data}, nil
}

func (m *mmapFile) Close() {
	if m == nil {
		return
	}
	if m.data != nil {
		_ = syscall.Munmap(m.data)
		m.data = nil
	}
	if m.f != nil {
		_ = m.f.Close()
		m.f = nil
	}
}

func statKey(path string) (fileKey, bool) {
	fi, err := os.Stat(path)
	if err != nil {
		return fileKey{}, false
	}
	st, ok := fi.Sys().(*syscall.Stat_t)
	if !ok {
		return fileKey{sz: fi.Size(), mt: fi.ModTime().UnixNano()}, true
	}
	return fileKey{dev: uint64(st.Dev), ino: uint64(st.Ino), sz: fi.Size(), mt: fi.ModTime().UnixNano()}, true
}

type idxCacheEntry struct {
	key fileKey
	idx *BinaryIndex
}

type dltCacheEntry struct {
	key fileKey
	dlt *DeltaIndex
}

type indexCache struct {
	mu     sync.Mutex
	bases  []idxCacheEntry
	deltas []dltCacheEntry
}

var globalCache indexCache

func (c *indexCache) PutBase(path string, idx *BinaryIndex) {
	k, ok := statKey(path)
	if !ok || len(idx.Nodes) > 300000 {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	for i := range c.bases {
		if c.bases[i].key == k {
			c.bases[i].idx = idx
			return
		}
	}
	if len(c.bases) >= 2 {
		copy(c.bases, c.bases[1:])
		c.bases[len(c.bases)-1] = idxCacheEntry{key: k, idx: idx}
	} else {
		c.bases = append(c.bases, idxCacheEntry{key: k, idx: idx})
	}
}

func (c *indexCache) GetBase(path string) (*BinaryIndex, error) {
	k, ok := statKey(path)
	if ok {
		c.mu.Lock()
		for i := range c.bases {
			if c.bases[i].key == k {
				idx := c.bases[i].idx
				// Move to back (LRU)
				if i < len(c.bases)-1 {
					e := c.bases[i]
					copy(c.bases[i:], c.bases[i+1:])
					c.bases[len(c.bases)-1] = e
				}
				c.mu.Unlock()
				return idx, nil
			}
		}
		c.mu.Unlock()
	}
	idx, err := ReadBinaryIndex(path)
	if err != nil {
		return nil, err
	}
	c.PutBase(path, idx)
	return idx, nil
}

func (c *indexCache) PutDelta(path string, dlt *DeltaIndex) {
	k, ok := statKey(path)
	if !ok {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	for i := range c.deltas {
		if c.deltas[i].key == k {
			c.deltas[i].dlt = dlt
			return
		}
	}
	if len(c.deltas) >= 16 {
		copy(c.deltas, c.deltas[1:])
		c.deltas[len(c.deltas)-1] = dltCacheEntry{key: k, dlt: dlt}
	} else {
		c.deltas = append(c.deltas, dltCacheEntry{key: k, dlt: dlt})
	}
}

func (c *indexCache) GetDelta(path string) (*DeltaIndex, error) {
	k, ok := statKey(path)
	if ok {
		c.mu.Lock()
		for i := range c.deltas {
			if c.deltas[i].key == k {
				dlt := c.deltas[i].dlt
				if i < len(c.deltas)-1 {
					e := c.deltas[i]
					copy(c.deltas[i:], c.deltas[i+1:])
					c.deltas[len(c.deltas)-1] = e
				}
				c.mu.Unlock()
				return dlt, nil
			}
		}
		c.mu.Unlock()
	}
	dlt, err := ReadDeltaIndex(path)
	if err != nil {
		return nil, err
	}
	c.PutDelta(path, dlt)
	return dlt, nil
}

// ============================================================================
// Section 4: VersionView (unified O(1)/O(log K) access over full or delta idx)
// ============================================================================

type ResolvedNode struct {
	Pos          uint32
	EndPos       uint32
	Parent       uint32
	ID           string
	Name         string
	Kind         string
	Hash         []byte
	Start        int64
	PrefixEnd    int64
	SuffixStart  int64
	Stop         int64
	Displacement int64
	Children     []byte
}

type VersionView struct {
	Base  *BinaryIndex
	Delta *DeltaIndex
}

func OpenVersionViewCached(dir string) (*VersionView, error) {
	base, err := globalCache.GetBase(filepath.Join(dir, "index.idx"))
	if err != nil {
		return nil, err
	}
	var delta *DeltaIndex
	dpath := filepath.Join(dir, "delta.idx")
	if _, err := os.Stat(dpath); err == nil {
		delta, err = globalCache.GetDelta(dpath)
		if err != nil {
			return nil, err
		}
	}
	return &VersionView{Base: base, Delta: delta}, nil
}

func (v *VersionView) Count() uint32 {
	if v.Delta != nil {
		return v.Delta.NodeCount
	}
	return uint32(len(v.Base.Nodes))
}

func (v *VersionView) shiftForSparse(pos uint32) int64 {
	sh := v.Delta.Shifts
	if len(sh) == 0 {
		return 0
	}
	i := sort.Search(len(sh), func(i int) bool { return sh[i].Pos > pos }) - 1
	if i < 0 {
		return 0
	}
	return sh[i].Delta
}

func (v *VersionView) resolveFromBase(n *NodeRec, pos, endpos, parent uint32, disp int64) ResolvedNode {
	return ResolvedNode{
		Pos:          pos,
		EndPos:       endpos,
		Parent:       parent,
		ID:           v.Base.IDStr(n),
		Name:         v.Base.NameStr(n),
		Kind:         v.Base.KindStr(n),
		Hash:         n.Hash[:v.Base.HashLen],
		Start:        n.Start,
		PrefixEnd:    n.PrefixEnd,
		SuffixStart:  n.SuffixStart,
		Stop:         n.Stop,
		Displacement: disp,
		Children:     v.Base.ChildBytes(n),
	}
}

func (v *VersionView) resolveFromOverride(n *NodeRec) ResolvedNode {
	var ch []byte
	if n.ChildLen != nullChild {
		ch = v.Delta.Children[n.ChildOff : n.ChildOff+n.ChildLen]
	}
	return ResolvedNode{
		Pos:          n.Pos,
		EndPos:       n.EndPos,
		Parent:       n.Parent,
		ID:           string(v.Delta.Strings[n.IDOff : n.IDOff+n.IDLen]),
		Name:         string(v.Delta.Strings[n.NameOff : n.NameOff+n.NameLen]),
		Kind:         string(v.Delta.Strings[n.KindOff : n.KindOff+n.KindLen]),
		Hash:         n.Hash[:v.Delta.HashLen],
		Start:        n.Start,
		PrefixEnd:    n.PrefixEnd,
		SuffixStart:  n.SuffixStart,
		Stop:         n.Stop,
		Displacement: 0,
		Children:     ch,
	}
}

func (v *VersionView) ByPos(pos uint32) (ResolvedNode, bool) {
	if pos == 0 {
		return ResolvedNode{}, false
	}
	if v.Delta == nil {
		if int(pos) > len(v.Base.Nodes) {
			return ResolvedNode{}, false
		}
		n := &v.Base.Nodes[pos-1]
		return v.resolveFromBase(n, n.Pos, n.EndPos, n.Parent, 0), true
	}
	if idx, ok := v.Delta.byPos[pos]; ok {
		return v.resolveFromOverride(&v.Delta.Overrides[idx]), true
	}
	if v.Delta.Mode == 1 {
		if int(pos) > len(v.Base.Nodes) {
			return ResolvedNode{}, false
		}
		n := &v.Base.Nodes[pos-1]
		return v.resolveFromBase(n, n.Pos, n.EndPos, n.Parent, v.shiftForSparse(pos)), true
	}
	sp := v.Delta.Spans
	i := sort.Search(len(sp), func(i int) bool { return sp[i].Pos > pos }) - 1
	if i < 0 || pos > sp[i].EndPos {
		return ResolvedNode{}, false
	}
	s := &sp[i]
	bpos := s.BasePos + (pos - s.Pos)
	n := &v.Base.Nodes[bpos-1]
	deltaPos := int64(s.Pos) - int64(s.BasePos)
	var parent uint32
	if bpos == s.BasePos {
		parent = s.RootParent
	} else {
		parent = uint32(int64(n.Parent) + deltaPos)
	}
	return v.resolveFromBase(n, pos, uint32(int64(n.EndPos)+deltaPos), parent, s.Shift), true
}

func (v *VersionView) ByID(id string) (ResolvedNode, bool) {
	if v.Delta == nil {
		n := v.Base.LookupID(id)
		if n == nil {
			return ResolvedNode{}, false
		}
		return v.resolveFromBase(n, n.Pos, n.EndPos, n.Parent, 0), true
	}
	if idx, ok := v.Delta.byID[id]; ok {
		return v.resolveFromOverride(&v.Delta.Overrides[idx]), true
	}
	n := v.Base.LookupID(id)
	if n == nil {
		return ResolvedNode{}, false
	}
	if v.Delta.Mode == 1 {
		return v.resolveFromBase(n, n.Pos, n.EndPos, n.Parent, v.shiftForSparse(n.Pos)), true
	}
	sb := v.Delta.spansByBas
	sp := v.Delta.Spans
	i := sort.Search(len(sb), func(i int) bool { return sp[sb[i]].BasePos > n.Pos }) - 1
	if i < 0 {
		return ResolvedNode{}, false
	}
	s := &sp[sb[i]]
	if n.Pos > s.BaseEnd {
		return ResolvedNode{}, false
	}
	deltaPos := int64(s.Pos) - int64(s.BasePos)
	var parent uint32
	if n.Pos == s.BasePos {
		parent = s.RootParent
	} else {
		parent = uint32(int64(n.Parent) + deltaPos)
	}
	return v.resolveFromBase(n, uint32(int64(n.Pos)+deltaPos), uint32(int64(n.EndPos)+deltaPos), parent, s.Shift), true
}

func (v *VersionView) ParentID(parentPos uint32) (string, bool) {
	if parentPos == 0 {
		return "", false
	}
	p, ok := v.ByPos(parentPos)
	if !ok {
		return "", false
	}
	return p.ID, true
}

// ============================================================================
// Section 5: Pure-Go SQLite 3 Bulk B-tree Writer + Simple Table Reader
// ============================================================================

const sqlPageSize = 8192

func putSQLVarint(dst []byte, v uint64) int {
	if v <= 0x7f {
		dst[0] = byte(v)
		return 1
	}
	if v <= 0x3fff {
		dst[0] = byte((v>>7)&0x7f | 0x80)
		dst[1] = byte(v & 0x7f)
		return 2
	}
	if v <= 0x1fffff {
		dst[0] = byte((v>>14)&0x7f | 0x80)
		dst[1] = byte((v>>7)&0x7f | 0x80)
		dst[2] = byte(v & 0x7f)
		return 3
	}
	if v <= 0x0fffffff {
		dst[0] = byte((v>>21)&0x7f | 0x80)
		dst[1] = byte((v>>14)&0x7f | 0x80)
		dst[2] = byte((v>>7)&0x7f | 0x80)
		dst[3] = byte(v & 0x7f)
		return 4
	}
	if v&(uint64(0xff)<<56) != 0 {
		dst[8] = byte(v)
		v >>= 8
		for i := 7; i >= 0; i-- {
			dst[i] = byte(v&0x7f | 0x80)
			v >>= 7
		}
		return 9
	}
	var tmp [9]byte
	n := 0
	tmp[n] = byte(v & 0x7f)
	v >>= 7
	n++
	for v > 0 {
		tmp[n] = byte(v&0x7f | 0x80)
		v >>= 7
		n++
	}
	for i := 0; i < n; i++ {
		dst[i] = tmp[n-1-i]
	}
	return n
}

func getSQLVarint(b []byte) (uint64, int) {
	var v uint64
	for i := 0; i < 8; i++ {
		c := b[i]
		v = (v << 7) | uint64(c&0x7f)
		if c&0x80 == 0 {
			return v, i + 1
		}
	}
	return (v << 8) | uint64(b[8]), 9
}

type sqlValKind uint8

const (
	sqlNull sqlValKind = iota
	sqlInt
	sqlText
	sqlBlob
)

type sqlVal struct {
	kind sqlValKind
	i    int64
	s    string
	b    []byte
}

func svNull() sqlVal          { return sqlVal{kind: sqlNull} }
func svInt(i int64) sqlVal    { return sqlVal{kind: sqlInt, i: i} }
func svText(s string) sqlVal  { return sqlVal{kind: sqlText, s: s} }
func svBlob(b []byte) sqlVal  { return sqlVal{kind: sqlBlob, b: b} }
func svBytes(b []byte) sqlVal { return sqlVal{kind: sqlText, b: b} }

func sqlIntSerial(i int64) (uint64, int) {
	if i == 0 {
		return 8, 0
	}
	if i == 1 {
		return 9, 0
	}
	if i >= -128 && i <= 127 {
		return 1, 1
	}
	if i >= -32768 && i <= 32767 {
		return 2, 2
	}
	if i >= -8388608 && i <= 8388607 {
		return 3, 3
	}
	if i >= -2147483648 && i <= 2147483647 {
		return 4, 4
	}
	if i >= -140737488355328 && i <= 140737488355327 {
		return 5, 6
	}
	return 6, 8
}

func encodeSQLRecord(dst []byte, vals []sqlVal) []byte {
	var hdr [128]byte
	hpos := 0
	bodyLen := 0
	for i := range vals {
		v := &vals[i]
		switch v.kind {
		case sqlNull:
			hdr[hpos] = 0
			hpos++
		case sqlInt:
			st, sz := sqlIntSerial(v.i)
			hpos += putSQLVarint(hdr[hpos:], st)
			bodyLen += sz
		case sqlText:
			n := len(v.s)
			if v.b != nil {
				n = len(v.b)
			}
			hpos += putSQLVarint(hdr[hpos:], uint64(13+2*n))
			bodyLen += n
		case sqlBlob:
			n := len(v.b)
			hpos += putSQLVarint(hdr[hpos:], uint64(12+2*n))
			bodyLen += n
		}
	}
	var szBuf [9]byte
	hdrTotal := hpos + 1
	szLen := putSQLVarint(szBuf[:], uint64(hdrTotal))
	if szLen > 1 {
		hdrTotal = hpos + szLen
		szLen = putSQLVarint(szBuf[:], uint64(hdrTotal))
	}
	total := szLen + hpos + bodyLen
	if cap(dst) < total {
		dst = make([]byte, total)
	} else {
		dst = dst[:total]
	}
	p := copy(dst, szBuf[:szLen])
	p += copy(dst[p:], hdr[:hpos])
	for i := range vals {
		v := &vals[i]
		switch v.kind {
		case sqlInt:
			_, sz := sqlIntSerial(v.i)
			u := uint64(v.i)
			for j := sz - 1; j >= 0; j-- {
				dst[p+j] = byte(u)
				u >>= 8
			}
			p += sz
		case sqlText:
			if v.b != nil {
				p += copy(dst[p:], v.b)
			} else {
				p += copy(dst[p:], v.s)
			}
		case sqlBlob:
			p += copy(dst[p:], v.b)
		}
	}
	return dst
}

type sqlWriter struct {
	f          *os.File
	bw         *bufio.Writer
	nextPageNo uint32
	schemaRows []schemaRow
	overflow   []byte
}

type schemaRow struct {
	typ      string
	name     string
	tblName  string
	rootPage uint32
	sql      string
}

func newSQLWriter(path string) (*sqlWriter, error) {
	f, err := os.Create(path)
	if err != nil {
		return nil, err
	}
	bw := bufio.NewWriterSize(f, 256<<10)
	var zero [sqlPageSize]byte
	if _, err := bw.Write(zero[:]); err != nil {
		f.Close()
		return nil, err
	}
	return &sqlWriter{f: f, bw: bw, nextPageNo: 2, overflow: make([]byte, sqlPageSize)}, nil
}

func (w *sqlWriter) writePage(page []byte) (uint32, error) {
	pgno := w.nextPageNo
	w.nextPageNo++
	if _, err := w.bw.Write(page); err != nil {
		return 0, err
	}
	return pgno, nil
}

func (w *sqlWriter) writeOverflow(rest []byte) (uint32, error) {
	const chunk = sqlPageSize - 4
	firstPage := w.nextPageNo
	for len(rest) > 0 {
		clear(w.overflow)
		n := len(rest)
		if n > chunk {
			n = chunk
			binary.BigEndian.PutUint32(w.overflow[0:4], w.nextPageNo+1)
		}
		copy(w.overflow[4:], rest[:n])
		rest = rest[n:]
		if _, err := w.writePage(w.overflow); err != nil {
			return 0, err
		}
	}
	return firstPage, nil
}

func localPayloadLen(pLen int, isTableLeaf bool) int {
	const u = sqlPageSize
	m := ((u-12)*32)/255 - 23
	var x int
	if isTableLeaf {
		x = u - 35
	} else {
		x = ((u-12)*64)/255 - 23
	}
	if pLen <= x {
		return pLen
	}
	k := m + ((pLen - m) % (u - 4))
	if k <= x {
		return k
	}
	return m
}

type tableLeafEntry struct {
	pgno     uint32
	maxRowid int64
}

func (w *sqlWriter) WriteTable(name, ddl string, next func() (int64, []byte, bool)) (uint32, error) {
	var page [sqlPageSize]byte
	var ptrs [sqlPageSize / 2]uint16
	numCells := 0
	contentStart := sqlPageSize
	var lastRowid int64
	var leaves []tableLeafEntry
	var cellHdr [18]byte

	flushLeaf := func() error {
		page[0] = 0x0d
		binary.BigEndian.PutUint16(page[3:5], uint16(numCells))
		binary.BigEndian.PutUint16(page[5:7], uint16(contentStart))
		for i := 0; i < numCells; i++ {
			binary.BigEndian.PutUint16(page[8+i*2:10+i*2], ptrs[i])
		}
		pgno, err := w.writePage(page[:])
		if err != nil {
			return err
		}
		leaves = append(leaves, tableLeafEntry{pgno: pgno, maxRowid: lastRowid})
		clear(page[:])
		numCells = 0
		contentStart = sqlPageSize
		return nil
	}

	for {
		rowid, payload, ok := next()
		if !ok {
			break
		}
		loc := localPayloadLen(len(payload), true)
		hasOvf := loc < len(payload)
		hn := putSQLVarint(cellHdr[0:], uint64(len(payload)))
		hn += putSQLVarint(cellHdr[hn:], uint64(rowid))
		cellLen := hn + loc
		if hasOvf {
			cellLen += 4
		}
		if numCells > 0 && contentStart-cellLen < 8+(numCells+1)*2 {
			if err := flushLeaf(); err != nil {
				return 0, err
			}
		}
		var ovfPage uint32
		if hasOvf {
			var err error
			ovfPage, err = w.writeOverflow(payload[loc:])
			if err != nil {
				return 0, err
			}
		}
		contentStart -= cellLen
		p := contentStart
		p += copy(page[p:], cellHdr[:hn])
		p += copy(page[p:], payload[:loc])
		if hasOvf {
			binary.BigEndian.PutUint32(page[p:p+4], ovfPage)
		}
		ptrs[numCells] = uint16(contentStart)
		numCells++
		lastRowid = rowid
	}
	if numCells > 0 || len(leaves) == 0 {
		if err := flushLeaf(); err != nil {
			return 0, err
		}
	}

	level := leaves
	for len(level) > 1 {
		var nextLevel []tableLeafEntry
		clear(page[:])
		numCells = 0
		contentStart = sqlPageSize
		var cell [13]byte

		flushInt := func(rightChild tableLeafEntry) error {
			page[0] = 0x05
			binary.BigEndian.PutUint16(page[3:5], uint16(numCells))
			binary.BigEndian.PutUint16(page[5:7], uint16(contentStart))
			binary.BigEndian.PutUint32(page[8:12], rightChild.pgno)
			for i := 0; i < numCells; i++ {
				binary.BigEndian.PutUint16(page[12+i*2:14+i*2], ptrs[i])
			}
			pgno, err := w.writePage(page[:])
			if err != nil {
				return err
			}
			nextLevel = append(nextLevel, tableLeafEntry{pgno: pgno, maxRowid: rightChild.maxRowid})
			clear(page[:])
			numCells = 0
			contentStart = sqlPageSize
			return nil
		}

		for i := 0; i < len(level)-1; i++ {
			e := level[i]
			binary.BigEndian.PutUint32(cell[0:4], e.pgno)
			clen := 4 + putSQLVarint(cell[4:], uint64(e.maxRowid))
			if numCells > 0 && contentStart-clen < 12+(numCells+1)*2 {
				if err := flushInt(e); err != nil {
					return 0, err
				}
				continue
			}
			contentStart -= clen
			copy(page[contentStart:], cell[:clen])
			ptrs[numCells] = uint16(contentStart)
			numCells++
		}
		if err := flushInt(level[len(level)-1]); err != nil {
			return 0, err
		}
		level = nextLevel
	}

	root := level[0].pgno
	w.schemaRows = append(w.schemaRows, schemaRow{typ: "table", name: name, tblName: name, rootPage: root, sql: ddl})
	return root, nil
}

func (w *sqlWriter) WriteIndexSafe(name, tblName, ddl string, count int, getPayload func(i int) []byte) (uint32, error) {
	var page [sqlPageSize]byte
	var ptrs [sqlPageSize / 2]uint16
	var cellHdr [9]byte
	if count == 0 {
		page[0] = 0x0a
		binary.BigEndian.PutUint16(page[5:7], uint16(sqlPageSize))
		root, err := w.writePage(page[:])
		if err != nil {
			return 0, err
		}
		w.schemaRows = append(w.schemaRows, schemaRow{typ: "index", name: name, tblName: tblName, rootPage: root, sql: ddl})
		return root, nil
	}

	type span struct{ start, end int }
	var leaves []span
	var seps []int
	used := 8
	curStart := 0
	for i := 0; i < count; i++ {
		pLen := len(getPayload(i))
		loc := localPayloadLen(pLen, false)
		var tmp [9]byte
		cellLen := putSQLVarint(tmp[:], uint64(pLen)) + loc
		if loc < pLen {
			cellLen += 4
		}
		if i > curStart && used+2+cellLen > sqlPageSize {
			if i == count-1 {
				leaves = append(leaves, span{curStart, i - 1})
				seps = append(seps, i-1)
				leaves = append(leaves, span{i, count})
				curStart = count
				break
			}
			leaves = append(leaves, span{curStart, i})
			seps = append(seps, i)
			curStart = i + 1
			used = 8
			continue
		}
		used += 2 + cellLen
	}
	if curStart < count {
		leaves = append(leaves, span{curStart, count})
	}

	childPages := make([]uint32, 0, len(leaves))
	sepKeys := make([][]byte, 0, len(seps))
	for _, s := range seps {
		p := getPayload(s)
		cp := make([]byte, len(p))
		copy(cp, p)
		sepKeys = append(sepKeys, cp)
	}

	for _, lf := range leaves {
		clear(page[:])
		numCells := 0
		contentStart := sqlPageSize
		for i := lf.start; i < lf.end; i++ {
			payload := getPayload(i)
			loc := localPayloadLen(len(payload), false)
			hasOvf := loc < len(payload)
			hn := putSQLVarint(cellHdr[:], uint64(len(payload)))
			cellLen := hn + loc
			if hasOvf {
				cellLen += 4
			}
			var ovfPage uint32
			if hasOvf {
				var err error
				ovfPage, err = w.writeOverflow(payload[loc:])
				if err != nil {
					return 0, err
				}
			}
			contentStart -= cellLen
			p := contentStart
			p += copy(page[p:], cellHdr[:hn])
			p += copy(page[p:], payload[:loc])
			if hasOvf {
				binary.BigEndian.PutUint32(page[p:p+4], ovfPage)
			}
			ptrs[numCells] = uint16(contentStart)
			numCells++
		}
		page[0] = 0x0a
		binary.BigEndian.PutUint16(page[3:5], uint16(numCells))
		binary.BigEndian.PutUint16(page[5:7], uint16(contentStart))
		for i := 0; i < numCells; i++ {
			binary.BigEndian.PutUint16(page[8+i*2:10+i*2], ptrs[i])
		}
		pgno, err := w.writePage(page[:])
		if err != nil {
			return 0, err
		}
		childPages = append(childPages, pgno)
	}

	for len(childPages) > 1 {
		nSeps := len(sepKeys)
		var intSpans []span
		var intProm []int
		used := 12
		cur := 0
		for i := 0; i < nSeps; i++ {
			pLen := len(sepKeys[i])
			loc := localPayloadLen(pLen, false)
			var tmp [9]byte
			cellLen := 4 + putSQLVarint(tmp[:], uint64(pLen)) + loc
			if loc < pLen {
				cellLen += 4
			}
			if i > cur && used+2+cellLen > sqlPageSize {
				if i == nSeps-1 {
					intSpans = append(intSpans, span{cur, i - 1})
					intProm = append(intProm, i-1)
					intSpans = append(intSpans, span{i, nSeps})
					cur = nSeps
					break
				}
				intSpans = append(intSpans, span{cur, i})
				intProm = append(intProm, i)
				cur = i + 1
				used = 12
				continue
			}
			used += 2 + cellLen
		}
		if cur < nSeps {
			intSpans = append(intSpans, span{cur, nSeps})
		}

		nextPages := make([]uint32, 0, len(intSpans))
		nextSeps := make([][]byte, 0, len(intProm))
		for _, pIdx := range intProm {
			nextSeps = append(nextSeps, sepKeys[pIdx])
		}
		for _, sp := range intSpans {
			clear(page[:])
			numCells := 0
			contentStart := sqlPageSize
			for i := sp.start; i < sp.end; i++ {
				payload := sepKeys[i]
				loc := localPayloadLen(len(payload), false)
				hasOvf := loc < len(payload)
				hn := putSQLVarint(cellHdr[:], uint64(len(payload)))
				cellLen := 4 + hn + loc
				if hasOvf {
					cellLen += 4
				}
				var ovfPage uint32
				if hasOvf {
					var err error
					ovfPage, err = w.writeOverflow(payload[loc:])
					if err != nil {
						return 0, err
					}
				}
				contentStart -= cellLen
				p := contentStart
				binary.BigEndian.PutUint32(page[p:p+4], childPages[i])
				p += 4
				p += copy(page[p:], cellHdr[:hn])
				p += copy(page[p:], payload[:loc])
				if hasOvf {
					binary.BigEndian.PutUint32(page[p:p+4], ovfPage)
				}
				ptrs[numCells] = uint16(contentStart)
				numCells++
			}
			page[0] = 0x02
			binary.BigEndian.PutUint16(page[3:5], uint16(numCells))
			binary.BigEndian.PutUint16(page[5:7], uint16(contentStart))
			binary.BigEndian.PutUint32(page[8:12], childPages[sp.end])
			for i := 0; i < numCells; i++ {
				binary.BigEndian.PutUint16(page[12+i*2:14+i*2], ptrs[i])
			}
			pgno, err := w.writePage(page[:])
			if err != nil {
				return 0, err
			}
			nextPages = append(nextPages, pgno)
		}
		childPages = nextPages
		sepKeys = nextSeps
	}

	root := childPages[0]
	w.schemaRows = append(w.schemaRows, schemaRow{typ: "index", name: name, tblName: tblName, rootPage: root, sql: ddl})
	return root, nil
}

func (w *sqlWriter) Close() error {
	if err := w.bw.Flush(); err != nil {
		w.f.Close()
		return err
	}
	var p1 [sqlPageSize]byte
	copy(p1[0:16], "SQLite format 3\x00")
	binary.BigEndian.PutUint16(p1[16:18], uint16(sqlPageSize))
	p1[18] = 1
	p1[19] = 1
	p1[21] = 64
	p1[22] = 32
	p1[23] = 32
	binary.BigEndian.PutUint32(p1[24:28], 1)
	binary.BigEndian.PutUint32(p1[28:32], w.nextPageNo-1)
	binary.BigEndian.PutUint32(p1[40:44], 1)
	binary.BigEndian.PutUint32(p1[44:48], 4)
	binary.BigEndian.PutUint32(p1[56:60], 1)
	binary.BigEndian.PutUint32(p1[92:96], 1)
	binary.BigEndian.PutUint32(p1[96:100], 3046000)

	numCells := len(w.schemaRows)
	contentStart := sqlPageSize
	var ptrs [64]uint16
	var recBuf []byte
	var cellHdr [18]byte
	for i, sr := range w.schemaRows {
		recBuf = encodeSQLRecord(recBuf, []sqlVal{
			svText(sr.typ), svText(sr.name), svText(sr.tblName), svInt(int64(sr.rootPage)), svText(sr.sql),
		})
		hn := putSQLVarint(cellHdr[0:], uint64(len(recBuf)))
		hn += putSQLVarint(cellHdr[hn:], uint64(i+1))
		cellLen := hn + len(recBuf)
		contentStart -= cellLen
		p := contentStart
		p += copy(p1[p:], cellHdr[:hn])
		copy(p1[p:], recBuf)
		ptrs[i] = uint16(contentStart)
	}
	p1[100] = 0x0d
	binary.BigEndian.PutUint16(p1[103:105], uint16(numCells))
	binary.BigEndian.PutUint16(p1[105:107], uint16(contentStart))
	for i := 0; i < numCells; i++ {
		binary.BigEndian.PutUint16(p1[108+i*2:110+i*2], ptrs[i])
	}
	if _, err := w.f.WriteAt(p1[:], 0); err != nil {
		w.f.Close()
		return err
	}
	return w.f.Close()
}

// ReadChangesTable streams `SELECT data FROM changes ORDER BY seq` directly from SQLite 3 file.
func ReadChangesTable(dbPath string, fn func(data []byte) error) error {
	f, err := os.Open(dbPath)
	if err != nil {
		return err
	}
	defer f.Close()
	fi, err := f.Stat()
	if err != nil {
		return err
	}
	// If DB <= 32 MiB, read once into memory to eliminate thousands of ReadAt syscalls!
	var mem []byte
	if fi.Size() <= 32<<20 {
		mem, err = os.ReadFile(dbPath)
		if err != nil {
			return err
		}
	}
	var hdr [100]byte
	if mem != nil {
		if len(mem) < 100 {
			return errors.New("short sqlite3")
		}
		copy(hdr[:], mem[:100])
	} else if _, err := io.ReadFull(f, hdr[:]); err != nil {
		return err
	}
	if string(hdr[0:16]) != "SQLite format 3\x00" {
		return errors.New("not sqlite3")
	}
	pgSize := int(binary.BigEndian.Uint16(hdr[16:18]))
	if pgSize == 1 {
		pgSize = 65536
	}
	usable := pgSize - int(hdr[20])
	xTable := usable - 35
	mTable := ((usable-12)*32)/255 - 23

	getPage := func(pgno uint32, dst []byte) ([]byte, error) {
		off := int64(pgno-1) * int64(pgSize)
		if mem != nil {
			return mem[off : off+int64(pgSize)], nil
		}
		_, err := f.ReadAt(dst, off)
		return dst, err
	}

	var ovfBuf []byte
	extractPayload := func(page []byte, cellOff int, dst []byte) ([]byte, error) {
		pLen, n1 := getSQLVarint(page[cellOff:])
		_, n2 := getSQLVarint(page[cellOff+n1:])
		body := cellOff + n1 + n2
		total := int(pLen)
		loc := total
		if total > xTable {
			k := mTable + ((total - mTable) % (usable - 4))
			if k <= xTable {
				loc = k
			} else {
				loc = mTable
			}
		}
		if loc == total {
			return page[body : body+total], nil
		}
		if cap(dst) < total {
			dst = make([]byte, total)
		} else {
			dst = dst[:total]
		}
		copy(dst, page[body:body+loc])
		ovf := binary.BigEndian.Uint32(page[body+loc : body+loc+4])
		pos := loc
		if mem == nil && ovfBuf == nil {
			ovfBuf = make([]byte, pgSize)
		}
		for pos < total && ovf != 0 {
			op, err := getPage(ovf, ovfBuf)
			if err != nil {
				return nil, err
			}
			ovf = binary.BigEndian.Uint32(op[0:4])
			take := usable - 4
			if pos+take > total {
				take = total - pos
			}
			copy(dst[pos:pos+take], op[4:4+take])
			pos += take
		}
		return dst, nil
	}

	parseColBytes := func(rec []byte, targetCol int) ([]byte, int64) {
		hdrSz, off := getSQLVarint(rec)
		hdrEnd := int(hdrSz)
		bodyOff := hdrEnd
		col := 0
		for off < hdrEnd {
			st, n := getSQLVarint(rec[off:])
			off += n
			var valLen int
			var intVal int64
			switch {
			case st == 0 || st == 8 || st == 9:
				if st == 9 {
					intVal = 1
				}
			case st >= 1 && st <= 4:
				valLen = int(st)
			case st == 5:
				valLen = 6
			case st == 6 || st == 7:
				valLen = 8
			case st >= 12 && st%2 == 0:
				valLen = int((st - 12) / 2)
			case st >= 13 && st%2 == 1:
				valLen = int((st - 13) / 2)
			}
			if col == targetCol {
				if st >= 1 && st <= 6 {
					var v int64
					if rec[bodyOff]&0x80 != 0 {
						v = -1
					}
					for j := 0; j < valLen; j++ {
						v = (v << 8) | int64(rec[bodyOff+j])
					}
					return nil, v
				}
				if st == 8 || st == 9 {
					return nil, intVal
				}
				return rec[bodyOff : bodyOff+valLen], 0
			}
			bodyOff += valLen
			col++
		}
		return nil, 0
	}

	var p1Buf []byte
	if mem == nil {
		p1Buf = make([]byte, pgSize)
	}
	p1, err := getPage(1, p1Buf)
	if err != nil {
		return err
	}
	var rootPage uint32
	var scratch []byte
	var findSchema func(pg []byte, hdrOff int) error
	findSchema = func(pg []byte, hdrOff int) error {
		pt := pg[hdrOff]
		nc := int(binary.BigEndian.Uint16(pg[hdrOff+3 : hdrOff+5]))
		if pt == 0x0d {
			for i := 0; i < nc; i++ {
				co := int(binary.BigEndian.Uint16(pg[hdrOff+8+i*2 : hdrOff+10+i*2]))
				rec, err := extractPayload(pg, co, scratch)
				if err != nil {
					return err
				}
				typ, _ := parseColBytes(rec, 0)
				name, _ := parseColBytes(rec, 1)
				if string(typ) == "table" && string(name) == "changes" {
					_, rp := parseColBytes(rec, 3)
					rootPage = uint32(rp)
					return nil
				}
			}
			return nil
		}
		if pt == 0x05 {
			var childBuf []byte
			if mem == nil {
				childBuf = make([]byte, pgSize)
			}
			for i := 0; i < nc && rootPage == 0; i++ {
				co := int(binary.BigEndian.Uint16(pg[hdrOff+12+i*2 : hdrOff+14+i*2]))
				cp := binary.BigEndian.Uint32(pg[co : co+4])
				ch, err := getPage(cp, childBuf)
				if err != nil {
					return err
				}
				if err := findSchema(ch, 0); err != nil {
					return err
				}
			}
			if rootPage == 0 {
				rp := binary.BigEndian.Uint32(pg[hdrOff+8 : hdrOff+12])
				ch, err := getPage(rp, childBuf)
				if err != nil {
					return err
				}
				return findSchema(ch, 0)
			}
		}
		return nil
	}
	if err := findSchema(p1, 100); err != nil {
		return err
	}
	if rootPage == 0 {
		return errors.New("changes table not found")
	}

	var walk func(pgno uint32) error
	walk = func(pgno uint32) error {
		var pgBuf []byte
		if mem == nil {
			pgBuf = make([]byte, pgSize)
		}
		pg, err := getPage(pgno, pgBuf)
		if err != nil {
			return err
		}
		pt := pg[0]
		nc := int(binary.BigEndian.Uint16(pg[3:5]))
		if pt == 0x0d {
			for i := 0; i < nc; i++ {
				co := int(binary.BigEndian.Uint16(pg[8+i*2 : 10+i*2]))
				rec, err := extractPayload(pg, co, scratch)
				if err != nil {
					return err
				}
				data, _ := parseColBytes(rec, 1)
				if err := fn(data); err != nil {
					return err
				}
			}
			return nil
		}
		if pt == 0x05 {
			for i := 0; i < nc; i++ {
				co := int(binary.BigEndian.Uint16(pg[12+i*2 : 14+i*2]))
				cp := binary.BigEndian.Uint32(pg[co : co+4])
				if err := walk(cp); err != nil {
					return err
				}
			}
			rp := binary.BigEndian.Uint32(pg[8:12])
			return walk(rp)
		}
		return errors.New("unexpected btree page type")
	}
	return walk(rootPage)
}

// ============================================================================
// Section 6: Ultra-Fast Streaming RFC-8259 JSON Scanner (Batch-Hashed + Zero-Alloc)
// ============================================================================

type jsonStream struct {
	r       io.Reader
	file    *os.File
	buf     []byte
	pos     int
	end     int
	baseOff int64
	eof     bool
	// Raw range flushing hooks during scanRawValue
	rawMark int // -1 if not capturing raw slice
	rawH    *nodeHasher
	rawCap  *[]byte
}

func newJSONStream(r io.Reader, f *os.File) *jsonStream {
	return &jsonStream{r: r, file: f, buf: make([]byte, 512<<10), rawMark: -1}
}

func newJSONSliceStream(data []byte, baseOff int64) *jsonStream {
	return &jsonStream{buf: data, pos: 0, end: len(data), baseOff: baseOff, eof: true, rawMark: -1}
}

func (j *jsonStream) absOff() int64 { return j.baseOff + int64(j.pos) }

func (j *jsonStream) flushRaw(upto int) {
	if j.rawMark >= 0 && upto > j.rawMark {
		chunk := j.buf[j.rawMark:upto]
		if j.rawH != nil {
			j.rawH.Write(chunk)
		}
		if j.rawCap != nil {
			*j.rawCap = append(*j.rawCap, chunk...)
		}
		j.rawMark = upto
	}
}

func (j *jsonStream) fill() error {
	if j.eof {
		return io.EOF
	}
	if j.rawMark >= 0 {
		j.flushRaw(j.pos)
	}
	rem := j.end - j.pos
	if j.pos > 0 {
		copy(j.buf, j.buf[j.pos:j.end])
		j.baseOff += int64(j.pos)
		j.pos = 0
		j.end = rem
		if j.rawMark >= 0 {
			j.rawMark = 0
		}
	}
	if j.end == len(j.buf) {
		nb := make([]byte, len(j.buf)*2)
		copy(nb, j.buf)
		j.buf = nb
	}
	n, err := j.r.Read(j.buf[j.end:])
	j.end += n
	if err == io.EOF {
		j.eof = true
		if n == 0 {
			return io.EOF
		}
		return nil
	}
	return err
}

func (j *jsonStream) ensure(need int) error {
	for j.end-j.pos < need {
		if j.eof {
			return io.EOF
		}
		if err := j.fill(); err != nil && j.end-j.pos < need {
			return err
		}
	}
	return nil
}

func (j *jsonStream) skipWS() error {
	for {
		p := j.pos
		e := j.end
		b := j.buf
		for p < e {
			c := b[p]
			if c > ' ' || (c != ' ' && c != '\n' && c != '\r' && c != '\t') {
				j.pos = p
				return nil
			}
			p++
		}
		j.pos = p
		if err := j.fill(); err != nil {
			return err
		}
	}
}

func (j *jsonStream) peekByte() (byte, error) {
	if j.pos < j.end && j.buf[j.pos] > ' ' {
		return j.buf[j.pos], nil
	}
	if err := j.skipWS(); err != nil {
		return 0, err
	}
	return j.buf[j.pos], nil
}

func (j *jsonStream) expectByte(want byte) error {
	if j.pos < j.end && j.buf[j.pos] == want {
		j.pos++
		return nil
	}
	if err := j.skipWS(); err != nil {
		return err
	}
	if j.buf[j.pos] != want {
		return fmt.Errorf("expected %c at offset %d", want, j.absOff())
	}
	j.pos++
	return nil
}

func (j *jsonStream) skipAhead(n int64) error {
	avail := int64(j.end - j.pos)
	if n <= avail {
		j.pos += int(n)
		return nil
	}
	target := j.absOff() + n
	if j.file != nil {
		if _, err := j.file.Seek(target, io.SeekStart); err != nil {
			return err
		}
		j.baseOff = target
		j.pos = 0
		j.end = 0
		j.eof = false
		return nil
	}
	return errors.New("cannot seek non-file stream")
}

func (j *jsonStream) readStringDecoded(dst []byte) ([]byte, error) {
	if j.pos >= j.end || j.buf[j.pos] <= ' ' {
		if err := j.skipWS(); err != nil {
			return nil, err
		}
	}
	if j.buf[j.pos] != '"' {
		return nil, fmt.Errorf("expected string at %d", j.absOff())
	}
	j.pos++
	// Fast path: unescaped ASCII string inside buffer (99% of JSON keys!)
	b := j.buf
	p := j.pos
	e := j.end
	start := p
	for p < e {
		c := b[p]
		if c == '"' {
			dst = append(dst[:0], b[start:p]...)
			j.pos = p + 1
			return dst, nil
		}
		if c == '\\' || c < 0x20 || c >= 0x80 {
			break
		}
		p++
	}
	dst = append(dst[:0], b[start:p]...)
	j.pos = p
	for {
		b = j.buf
		p = j.pos
		e = j.end
		start = p
		for p < e {
			c := b[p]
			if c == '"' {
				dst = append(dst, b[start:p]...)
				j.pos = p + 1
				return dst, nil
			}
			if c == '\\' {
				dst = append(dst, b[start:p]...)
				j.pos = p + 1
				var err error
				dst, err = j.readEscape(dst)
				if err != nil {
					return nil, err
				}
				goto nextChunk
			}
			if c < 0x20 {
				return nil, errors.New("unescaped control char")
			}
			if c >= 0x80 {
				if e-p < 4 && !j.eof {
					dst = append(dst, b[start:p]...)
					j.pos = p
					if err := j.fill(); err != nil && err != io.EOF {
						return nil, err
					}
					goto nextChunk
				}
				r, sz := utf8.DecodeRune(b[p:e])
				if r == utf8.RuneError && sz == 1 {
					return nil, errors.New("invalid utf8")
				}
				p += sz
				continue
			}
			p++
		}
		dst = append(dst, b[start:p]...)
		j.pos = p
		if err := j.fill(); err != nil {
			return nil, errors.New("unterminated string")
		}
	nextChunk:
	}
}

func (j *jsonStream) readHex4() (rune, error) {
	if err := j.ensure(4); err != nil {
		return 0, errors.New("truncated unicode escape")
	}
	var r rune
	for i := 0; i < 4; i++ {
		c := j.buf[j.pos+i]
		r <<= 4
		switch {
		case c >= '0' && c <= '9':
			r |= rune(c - '0')
		case c >= 'a' && c <= 'f':
			r |= rune(c - 'a' + 10)
		case c >= 'A' && c <= 'F':
			r |= rune(c - 'A' + 10)
		default:
			return 0, errors.New("invalid hex escape")
		}
	}
	j.pos += 4
	return r, nil
}

func (j *jsonStream) readEscape(dst []byte) ([]byte, error) {
	if err := j.ensure(1); err != nil {
		return nil, errors.New("truncated escape")
	}
	c := j.buf[j.pos]
	j.pos++
	switch c {
	case '"', '\\', '/':
		return append(dst, c), nil
	case 'b':
		return append(dst, '\b'), nil
	case 'f':
		return append(dst, '\f'), nil
	case 'n':
		return append(dst, '\n'), nil
	case 'r':
		return append(dst, '\r'), nil
	case 't':
		return append(dst, '\t'), nil
	case 'u':
		r1, err := j.readHex4()
		if err != nil {
			return nil, err
		}
		if utf16.IsSurrogate(r1) {
			if j.ensure(2) == nil && j.buf[j.pos] == '\\' && j.buf[j.pos+1] == 'u' {
				j.pos += 2
				r2, err := j.readHex4()
				if err != nil {
					return nil, err
				}
				r1 = utf16.DecodeRune(r1, r2)
			} else {
				r1 = utf8.RuneError
			}
		}
		return utf8.AppendRune(dst, r1), nil
	default:
		return nil, errors.New("invalid escape char")
	}
}

// scanRawValue validates a complete JSON value and hashes its exact raw bytes in ONE batch!
func (j *jsonStream) scanRawValue(h *nodeHasher, capture *[]byte, dupStack []dupSet) error {
	if j.pos >= j.end || j.buf[j.pos] <= ' ' {
		if err := j.skipWS(); err != nil {
			return err
		}
	}
	j.rawH = h
	j.rawCap = capture
	j.rawMark = j.pos
	err := j.validateValue(dupStack, 0)
	if err == nil {
		j.flushRaw(j.pos)
	}
	j.rawMark = -1
	j.rawH = nil
	j.rawCap = nil
	return err
}

// skipStringFast validates a JSON string without copying bytes.
func (j *jsonStream) skipStringFast() error {
	if j.buf[j.pos] != '"' {
		return errors.New("expected string")
	}
	j.pos++
	for {
		b := j.buf
		p := j.pos
		e := j.end
		for p < e && safeStrChar[b[p]] {
			p++
		}
		for p < e {
			c := b[p]
			if c == '"' {
				j.pos = p + 1
				return nil
			}
			if c == '\\' {
				p++
				if p >= e {
					j.pos = p
					if err := j.fill(); err != nil {
						return errors.New("unterminated escape")
					}
					b = j.buf
					p = j.pos
					e = j.end
				}
				ec := b[p]
				switch ec {
				case '"', '\\', '/', 'b', 'f', 'n', 'r', 't':
					p++
				case 'u':
					p++
					for k := 0; k < 4; k++ {
						if p >= e {
							j.pos = p
							if err := j.fill(); err != nil {
								return errors.New("truncated hex")
							}
							b = j.buf
							p = j.pos
							e = j.end
						}
						hc := b[p]
						if !((hc >= '0' && hc <= '9') || (hc >= 'a' && hc <= 'f') || (hc >= 'A' && hc <= 'F')) {
							return errors.New("invalid hex")
						}
						p++
					}
				default:
					return errors.New("invalid escape")
				}
				continue
			}
			if c < 0x20 {
				return errors.New("control char")
			}
			if c >= 0x80 {
				if e-p < 4 && !j.eof {
					j.pos = p
					if err := j.fill(); err != nil && err != io.EOF {
						return err
					}
					b = j.buf
					p = j.pos
					e = j.end
				}
				r, sz := utf8.DecodeRune(b[p:e])
				if r == utf8.RuneError && sz == 1 {
					return errors.New("invalid utf8")
				}
				p += sz
				continue
			}
			p++
		}
		j.pos = p
		if err := j.fill(); err != nil {
			return errors.New("unterminated string")
		}
	}
}

func (j *jsonStream) skipNumberFast() error {
	p := j.pos
	e := j.end
	b := j.buf
	if e-p >= 32 || j.eof {
		if b[p] == '-' {
			p++
			if p >= e {
				return errors.New("bad number")
			}
		}
		if b[p] == '0' {
			p++
		} else if b[p] >= '1' && b[p] <= '9' {
			p++
			for p < e && b[p] >= '0' && b[p] <= '9' {
				p++
			}
		} else {
			return errors.New("bad number")
		}
		if p < e && b[p] == '.' {
			p++
			if p >= e || b[p] < '0' || b[p] > '9' {
				if p < e || j.eof {
					return errors.New("bad fraction")
				}
				goto slow
			}
			for p < e && b[p] >= '0' && b[p] <= '9' {
				p++
			}
		}
		if p < e && (b[p] == 'e' || b[p] == 'E') {
			p++
			if p < e && (b[p] == '+' || b[p] == '-') {
				p++
			}
			if p >= e || b[p] < '0' || b[p] > '9' {
				if p < e || j.eof {
					return errors.New("bad exp")
				}
				goto slow
			}
			for p < e && b[p] >= '0' && b[p] <= '9' {
				p++
			}
		}
		if p < e || j.eof {
			j.pos = p
			return nil
		}
	}
slow:
	nextC := func() (byte, bool) {
		if j.pos >= j.end {
			if err := j.fill(); err != nil {
				return 0, false
			}
		}
		return j.buf[j.pos], true
	}
	c, ok := nextC()
	if !ok {
		return errors.New("bad number")
	}
	if c == '-' {
		j.pos++
		c, ok = nextC()
		if !ok {
			return errors.New("bad number")
		}
	}
	if c == '0' {
		j.pos++
	} else if c >= '1' && c <= '9' {
		for ok && c >= '0' && c <= '9' {
			j.pos++
			c, ok = nextC()
		}
	} else {
		return errors.New("bad number")
	}
	c, ok = nextC()
	if ok && c == '.' {
		j.pos++
		c, ok = nextC()
		if !ok || c < '0' || c > '9' {
			return errors.New("bad fraction")
		}
		for ok && c >= '0' && c <= '9' {
			j.pos++
			c, ok = nextC()
		}
	}
	if ok && (c == 'e' || c == 'E') {
		j.pos++
		c, ok = nextC()
		if ok && (c == '+' || c == '-') {
			j.pos++
			c, ok = nextC()
		}
		if !ok || c < '0' || c > '9' {
			return errors.New("bad exp")
		}
		for ok && c >= '0' && c <= '9' {
			j.pos++
			c, ok = nextC()
		}
	}
	return nil
}

func (j *jsonStream) skipLitFast(lit string) error {
	if j.end-j.pos < len(lit) {
		if err := j.ensure(len(lit)); err != nil {
			return errors.New("truncated literal")
		}
	}
	if string(j.buf[j.pos:j.pos+len(lit)]) != lit {
		return errors.New("invalid literal")
	}
	j.pos += len(lit)
	return nil
}

func (j *jsonStream) validateValue(dupStack []dupSet, depth int) error {
	c := j.buf[j.pos]
	switch c {
	case '"':
		return j.skipStringFast()
	case '{':
		if depth >= len(dupStack) {
			return errors.New("nested value too deep")
		}
		j.pos++
		if j.pos >= j.end || j.buf[j.pos] <= ' ' {
			if err := j.skipWS(); err != nil {
				return err
			}
		}
		if j.buf[j.pos] == '}' {
			j.pos++
			return nil
		}
		ds := &dupStack[depth]
		ds.Reset()
		var decBuf [64]byte
		for {
			// Fast path: unescaped key inside buffer
			if j.buf[j.pos] != '"' {
				return errors.New("expected key")
			}
			kStart := j.pos + 1
			p := kStart
			e := j.end
			b := j.buf
			simple := true
			for p < e {
				ch := b[p]
				if ch == '"' {
					break
				}
				if ch == '\\' || ch < 0x20 || ch >= 0x80 {
					simple = false
					break
				}
				p++
			}
			if simple && p < e {
				if j.eof {
					if !ds.InsertSlice(b[kStart:p]) {
						return errors.New("duplicate key")
					}
				} else if !ds.InsertBytes(b[kStart:p]) {
					return errors.New("duplicate key")
				}
				j.pos = p + 1
			} else {
				kb, err := j.readStringDecoded(decBuf[:0])
				if err != nil {
					return err
				}
				if j.eof {
					cp := append([]byte(nil), kb...)
					if !ds.InsertSlice(cp) {
						return errors.New("duplicate key")
					}
				} else if !ds.InsertBytes(kb) {
					return errors.New("duplicate key")
				}
			}
			if j.pos >= j.end || j.buf[j.pos] != ':' {
				if err := j.expectByte(':'); err != nil {
					return err
				}
			} else {
				j.pos++
			}
			if j.pos >= j.end || j.buf[j.pos] <= ' ' {
				if err := j.skipWS(); err != nil {
					return err
				}
			}
			if err := j.validateValue(dupStack, depth+1); err != nil {
				return err
			}
			if j.pos >= j.end || j.buf[j.pos] <= ' ' {
				if err := j.skipWS(); err != nil {
					return err
				}
			}
			nc := j.buf[j.pos]
			if nc == ',' {
				j.pos++
				if j.pos >= j.end || j.buf[j.pos] <= ' ' {
					if err := j.skipWS(); err != nil {
						return err
					}
				}
				continue
			}
			if nc == '}' {
				j.pos++
				return nil
			}
			return errors.New("expected , or }")
		}
	case '[':
		j.pos++
		if j.pos >= j.end || j.buf[j.pos] <= ' ' {
			if err := j.skipWS(); err != nil {
				return err
			}
		}
		if j.buf[j.pos] == ']' {
			j.pos++
			return nil
		}
		for {
			if err := j.validateValue(dupStack, depth+1); err != nil {
				return err
			}
			if j.pos >= j.end || j.buf[j.pos] <= ' ' {
				if err := j.skipWS(); err != nil {
					return err
				}
			}
			nc := j.buf[j.pos]
			if nc == ',' {
				j.pos++
				if j.pos >= j.end || j.buf[j.pos] <= ' ' {
					if err := j.skipWS(); err != nil {
						return err
					}
				}
				continue
			}
			if nc == ']' {
				j.pos++
				return nil
			}
			return errors.New("expected , or ]")
		}
	case 't':
		return j.skipLitFast("true")
	case 'f':
		return j.skipLitFast("false")
	case 'n':
		return j.skipLitFast("null")
	default:
		if c == '-' || (c >= '0' && c <= '9') {
			return j.skipNumberFast()
		}
		return fmt.Errorf("unexpected char %q at %d", c, j.absOff())
	}
}

// extractRawObject extracts a balanced `{...}` object (zero-copy subslice when mmap-backed!).
func (j *jsonStream) extractRawObject() ([]byte, int64, error) {
	if err := j.skipWS(); err != nil {
		return nil, 0, err
	}
	if j.buf[j.pos] != '{' {
		return nil, 0, errors.New("expected {")
	}
	startOff := j.absOff()
	zeroCopy := j.eof
	startPos := j.pos
	var out []byte
	depth := 0
	inStr := false
	esc := false
	for {
		b := j.buf
		p := j.pos
		e := j.end
		segStart := p
		for p < e {
			c := b[p]
			if inStr {
				if esc {
					esc = false
					p++
					continue
				}
				for p < e {
					sc := b[p]
					if sc == '"' {
						inStr = false
						p++
						break
					}
					if sc == '\\' {
						p += 2
						if p > e {
							esc = true
							p = e
							break
						}
						continue
					}
					p++
				}
				continue
			}
			switch c {
			case '"':
				inStr = true
			case '{':
				depth++
			case '}':
				depth--
				if depth == 0 {
					p++
					j.pos = p
					if zeroCopy {
						return b[startPos:p], startOff, nil
					}
					out = append(out, b[segStart:p]...)
					return out, startOff, nil
				}
			}
			p++
		}
		if zeroCopy {
			return nil, 0, errors.New("unterminated object")
		}
		out = append(out, b[segStart:p]...)
		j.pos = p
		if err := j.fill(); err != nil {
			return nil, 0, errors.New("unterminated object")
		}
	}
}

// ============================================================================
// Section 7: Figma Document Scanner + Parallel Page Scan + Subtree Memcmp Delta
// ============================================================================

type pageInfo struct {
	ID    string `json:"id"`
	Name  string `json:"name"`
	Nodes uint32 `json:"nodes"`
}

type docScanner struct {
	js       *jsonStream
	useSHA   bool
	hashLen  int
	count    uint32
	hashers  []nodeHasher
	nodeDups []dupSet
	valDups  []dupSet
	baseMmap []byte
	keyBuf   []byte
	valBuf   []byte
	hashBuf  [32]byte
	pages    []pageInfo

	mode     int // 0=jsonl, 1=bin, 2=full, 3=delta
	bw       *bufio.Writer
	outBuf   []byte
	kindPool map[string]struct{ off, ln uint32 }

	fullIdx  *BinaryIndex
	parPages bool // enable 2-core parallel page scanning in mode 2

	baseIdx     *BinaryIndex
	baseFile    *os.File
	cmpBufA     []byte
	cmpBufB     []byte
	expectedPos uint32
	structural  bool
	overrides   []NodeRec
	ovStrings   []byte
	ovChildren  []byte
	ovKindPool  map[string]struct{ off, ln uint32 }
	spans       []SpanRec
	shiftsArr   []int64
	baseSeen    []bool
	changesBase []ChangeBaseRec
	overridesCt uint32
	maxOvLimit  uint32
}

const missingShift int64 = -1 << 63

var errNewBase = errors.New("new base required")

func (s *docScanner) initStacks() {
	if len(s.hashers) == 0 {
		s.hashers = make([]nodeHasher, 16)
		for i := range s.hashers {
			s.hashers[i].Init(s.useSHA)
		}
		s.nodeDups = make([]dupSet, 16)
		s.valDups = make([]dupSet, 64)
	}
}

func (s *docScanner) getHasher(depth int) *nodeHasher {
	if depth >= len(s.hashers) {
		old := len(s.hashers)
		ns := make([]nodeHasher, depth+16)
		copy(ns, s.hashers)
		for i := old; i < len(ns); i++ {
			ns[i].Init(s.useSHA)
		}
		s.hashers = ns
	}
	return &s.hashers[depth]
}

func (s *docScanner) getNodeDup(depth int) *dupSet {
	if depth >= len(s.nodeDups) {
		ns := make([]dupSet, depth+16)
		copy(ns, s.nodeDups)
		s.nodeDups = ns
	}
	return &s.nodeDups[depth]
}

func (s *docScanner) internKind(pool *[]byte, km map[string]struct{ off, ln uint32 }, k string) (uint32, uint32) {
	if v, ok := km[k]; ok {
		return v.off, v.ln
	}
	off := uint32(len(*pool))
	*pool = append(*pool, k...)
	ln := uint32(len(k))
	km[k] = struct{ off, ln uint32 }{off, ln}
	return off, ln
}

func (s *docScanner) appendStr(pool *[]byte, str string) (uint32, uint32) {
	off := uint32(len(*pool))
	*pool = append(*pool, str...)
	return off, uint32(len(str))
}

func (s *docScanner) appendChildJSON(pool *[]byte, children []string) (uint32, uint32) {
	if children == nil {
		return 0, nullChild
	}
	off := uint32(len(*pool))
	*pool = append(*pool, '[')
	for i, c := range children {
		if i > 0 {
			*pool = append(*pool, ',')
		}
		*pool = appendJSONString(*pool, c)
	}
	*pool = append(*pool, ']')
	return off, uint32(len(*pool)) - off
}

func appendJSONString(dst []byte, s string) []byte {
	dst = append(dst, '"')
	start := 0
	for i := 0; i < len(s); i++ {
		c := s[i]
		if c >= 0x20 && c != '"' && c != '\\' {
			continue
		}
		dst = append(dst, s[start:i]...)
		switch c {
		case '"':
			dst = append(dst, '\\', '"')
		case '\\':
			dst = append(dst, '\\', '\\')
		case '\b':
			dst = append(dst, '\\', 'b')
		case '\f':
			dst = append(dst, '\\', 'f')
		case '\n':
			dst = append(dst, '\\', 'n')
		case '\r':
			dst = append(dst, '\\', 'r')
		case '\t':
			dst = append(dst, '\\', 't')
		default:
			const hexDigits = "0123456789abcdef"
			dst = append(dst, '\\', 'u', '0', '0', hexDigits[c>>4], hexDigits[c&0xf])
		}
		start = i + 1
	}
	dst = append(dst, s[start:]...)
	dst = append(dst, '"')
	return dst
}

func (s *docScanner) peekNodeID() []byte {
	j := s.js
	if j.end-j.pos < 64 && !j.eof {
		_ = j.ensure(64)
	}
	b := j.buf
	p := j.pos
	e := j.end
	if p >= e || b[p] != '{' {
		return nil
	}
	p++
	for p < e && b[p] <= ' ' {
		p++
	}
	if p+5 >= e || b[p] != '"' || b[p+1] != 'i' || b[p+2] != 'd' || b[p+3] != '"' {
		return nil
	}
	p += 4
	for p < e && b[p] <= ' ' {
		p++
	}
	if p >= e || b[p] != ':' {
		return nil
	}
	p++
	for p < e && b[p] <= ' ' {
		p++
	}
	if p >= e || b[p] != '"' {
		return nil
	}
	p++
	start := p
	for p < e {
		c := b[p]
		if c == '"' {
			return b[start:p]
		}
		if c == '\\' || c < 0x20 {
			return nil
		}
		p++
	}
	return nil
}

func (s *docScanner) matchBaseSubtree(bp *NodeRec, curOff int64) bool {
	L := bp.Stop - bp.Start
	if L <= 0 {
		return false
	}
	j := s.js
	if s.baseMmap != nil && j.eof {
		endNew := int(curOff - j.baseOff + L)
		startNew := int(curOff - j.baseOff)
		if endNew > j.end || bp.Stop > int64(len(s.baseMmap)) {
			return false
		}
		a := j.buf[startNew:endNew]
		b := s.baseMmap[bp.Start:bp.Stop]
		// O(1) tail/mid probe: immediately rejects any length-changing ancestor subtree in ~2ns!
		if L >= 64 {
			if a[L-1] != b[L-1] || !bytes.Equal(a[L-16:L], b[L-16:L]) {
				return false
			}
		}
		return bytes.Equal(a, b)
	}
	avail := int64(j.end - j.pos)
	prefix := L
	if prefix > avail {
		prefix = avail
	}
	if prefix > int64(len(s.cmpBufB)) {
		prefix = int64(len(s.cmpBufB))
	}
	if prefix > 0 {
		n, err := s.baseFile.ReadAt(s.cmpBufB[:prefix], bp.Start)
		if (err != nil && err != io.EOF) || int64(n) != prefix {
			return false
		}
		if !bytes.Equal(j.buf[j.pos:j.pos+int(prefix)], s.cmpBufB[:prefix]) {
			return false
		}
	}
	done := prefix
	for done < L {
		chunk := L - done
		if chunk > int64(len(s.cmpBufB)) {
			chunk = int64(len(s.cmpBufB))
		}
		nb, err := s.baseFile.ReadAt(s.cmpBufB[:chunk], bp.Start+done)
		if (err != nil && err != io.EOF) || int64(nb) != chunk {
			return false
		}
		if done+chunk <= avail {
			if !bytes.Equal(j.buf[j.pos+int(done):j.pos+int(done+chunk)], s.cmpBufB[:chunk]) {
				return false
			}
		} else {
			na, err := j.file.ReadAt(s.cmpBufA[:chunk], curOff+done)
			if (err != nil && err != io.EOF) || int64(na) != chunk {
				return false
			}
			if !bytes.Equal(s.cmpBufA[:chunk], s.cmpBufB[:chunk]) {
				return false
			}
		}
		done += chunk
	}
	return true
}

func (s *docScanner) switchToStructural() {
	if s.structural {
		return
	}
	s.structural = true
	ovPos := make(map[uint32]struct{}, len(s.overrides))
	for i := range s.overrides {
		ovPos[s.overrides[i].Pos] = struct{}{}
	}
	n := uint32(len(s.baseIdx.Nodes))
	var p uint32 = 1
	for p <= n {
		sh := s.shiftsArr[p]
		if sh == missingShift {
			p++
			continue
		}
		if _, isOv := ovPos[p]; isOv {
			p++
			continue
		}
		startP := p
		for p <= n && s.shiftsArr[p] == sh {
			if _, isOv := ovPos[p]; isOv {
				break
			}
			p++
		}
		endP := p - 1
		s.spans = append(s.spans, SpanRec{
			Pos: startP, EndPos: endP, BasePos: startP, BaseEnd: endP,
			Shift: sh, RootParent: s.baseIdx.Nodes[startP-1].Parent,
		})
	}
}

func (s *docScanner) trySkipSubtree(parent uint32, parentID string, depth int) (string, uint16, bool, error) {
	if s.mode != 3 || (s.js.file == nil && !s.js.eof) || (s.baseFile == nil && s.baseMmap == nil) {
		return "", 0, false, nil
	}
	curOff := s.js.absOff()
	var bp *NodeRec
	if s.expectedPos >= 1 && int(s.expectedPos) <= len(s.baseIdx.Nodes) {
		cand := &s.baseIdx.Nodes[s.expectedPos-1]
		if !s.baseSeen[cand.Pos] && depth+int(cand.SubtreeDepth) <= 512 && s.matchBaseSubtree(cand, curOff) {
			bp = cand
		}
	}
	if bp == nil {
		if idBytes := s.peekNodeID(); len(idBytes) > 0 {
			if cand := s.baseIdx.LookupIDBytes(idBytes); cand != nil && !s.baseSeen[cand.Pos] && depth+int(cand.SubtreeDepth) <= 512 {
				if s.matchBaseSubtree(cand, curOff) {
					bp = cand
				}
			}
		}
	}
	if bp == nil {
		return "", 0, false, nil
	}

	subSize := bp.EndPos - bp.Pos + 1
	newPos := s.count + 1
	newEnd := s.count + subSize
	shift := curOff - bp.Start
	if err := s.js.skipAhead(bp.Stop - bp.Start); err != nil {
		return "", 0, false, err
	}
	s.count = newEnd
	s.expectedPos = bp.EndPos + 1
	for p := bp.Pos; p <= bp.EndPos; p++ {
		s.baseSeen[p] = true
	}
	if parent == 1 {
		s.pages = append(s.pages, pageInfo{ID: s.baseIdx.IDStr(bp), Name: s.baseIdx.NameStr(bp), Nodes: subSize})
	}
	if !s.structural && (newPos != bp.Pos || newEnd != bp.EndPos || parent != bp.Parent) {
		s.switchToStructural()
	}
	var baseParentID string
	if bp.Parent != 0 {
		baseParentID = s.baseIdx.IDStr(&s.baseIdx.Nodes[bp.Parent-1])
	}
	if parentID != baseParentID {
		s.changesBase = append(s.changesBase, ChangeBaseRec{ID: s.baseIdx.IDStr(bp), Pos: newPos, BasePos: bp.Pos, Moved: true})
	}
	if s.structural {
		s.spans = append(s.spans, SpanRec{Pos: newPos, EndPos: newEnd, BasePos: bp.Pos, BaseEnd: bp.EndPos, Shift: shift, RootParent: parent})
	} else {
		for p := bp.Pos; p <= bp.EndPos; p++ {
			s.shiftsArr[p] = shift
		}
	}
	return s.baseIdx.IDStr(bp), bp.SubtreeDepth, true, nil
}

type parPageJob struct {
	idx     int
	raw     []byte
	baseOff int64
}

type parPageOut struct {
	idx      int
	nodes    []NodeRec
	strings  []byte
	children []byte
	rootID   string
	rootName string
	maxDepth uint16
	err      error
}

func (s *docScanner) scanPagesParallel(docPos uint32) ([]string, uint16, error) {
	// Extract top-level page objects and scan them concurrently on 2 goroutines!
	jobs := make(chan parPageJob, 2)
	results := make(chan parPageOut, 4)

	workers := runtime.GOMAXPROCS(0)
	if workers > 2 {
		workers = 2
	}
	var wg sync.WaitGroup
	for w := 0; w < workers; w++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			ws := &docScanner{
				useSHA:   s.useSHA,
				hashLen:  s.hashLen,
				mode:     2,
				kindPool: make(map[string]struct{ off, ln uint32 }, 32),
			}
			ws.initStacks()
			for job := range jobs {
				ws.js = newJSONSliceStream(job.raw, job.baseOff)
				ws.count = 0
				ws.pages = ws.pages[:0]
				ws.fullIdx = &BinaryIndex{HashLen: s.hashLen}
				clear(ws.kindPool)
				// Scan page node at depth 1 with parent=0 (will be patched to docPos=1 on merge!)
				rid, rdepth, err := ws.scanNode(0, "", 1)
				var rname string
				if err == nil && len(ws.fullIdx.Nodes) > 0 {
					// Last emitted node in postorder is the page root
					rootRec := &ws.fullIdx.Nodes[len(ws.fullIdx.Nodes)-1]
					rname = string(ws.fullIdx.Strings[rootRec.NameOff : rootRec.NameOff+rootRec.NameLen])
				}
				results <- parPageOut{
					idx:      job.idx,
					nodes:    ws.fullIdx.Nodes,
					strings:  ws.fullIdx.Strings,
					children: ws.fullIdx.Children,
					rootID:   rid,
					rootName: rname,
					maxDepth: rdepth,
					err:      err,
				}
			}
		}()
	}

	// Collect results in background while producer streams pages from file
	var collected []parPageOut
	var collectDone sync.WaitGroup
	collectDone.Add(1)
	go func() {
		defer collectDone.Done()
		for r := range results {
			collected = append(collected, r)
		}
	}()

	pageIdx := 0
	var prodErr error
	for {
		raw, off, err := s.js.extractRawObject()
		if err != nil {
			prodErr = err
			break
		}
		jobs <- parPageJob{idx: pageIdx, raw: raw, baseOff: off}
		pageIdx++
		nc, err := s.js.peekByte()
		if err != nil {
			prodErr = err
			break
		}
		if nc == ',' {
			s.js.pos++
			continue
		}
		if nc == ']' {
			break
		}
		prodErr = errors.New("expected , or ]")
		break
	}
	close(jobs)
	wg.Wait()
	close(results)
	collectDone.Wait()

	if prodErr != nil {
		return nil, 0, prodErr
	}
	sort.Slice(collected, func(i, j int) bool { return collected[i].idx < collected[j].idx })
	var childIDs []string
	var maxD uint16
	for _, po := range collected {
		if po.err != nil {
			return nil, 0, po.err
		}
		if po.maxDepth+1 > maxD {
			maxD = po.maxDepth + 1
		}
		childIDs = append(childIDs, po.rootID)
		posOff := s.count
		strOff := uint32(len(s.fullIdx.Strings))
		chOff := uint32(len(s.fullIdx.Children))
		s.fullIdx.Strings = append(s.fullIdx.Strings, po.strings...)
		s.fullIdx.Children = append(s.fullIdx.Children, po.children...)
		for i := range po.nodes {
			n := po.nodes[i]
			n.Pos += posOff
			n.EndPos += posOff
			if n.Parent == 0 {
				n.Parent = docPos
			} else {
				n.Parent += posOff
			}
			n.IDOff += strOff
			n.NameOff += strOff
			n.KindOff += strOff
			if n.ChildLen != nullChild {
				n.ChildOff += chOff
			}
			s.fullIdx.Nodes = append(s.fullIdx.Nodes, n)
		}
		nNodes := uint32(len(po.nodes))
		s.count += nNodes
		s.pages = append(s.pages, pageInfo{ID: po.rootID, Name: po.rootName, Nodes: nNodes})
	}
	return childIDs, maxD, nil
}

func (s *docScanner) scanNode(parent uint32, parentID string, depth int) (string, uint16, error) {
	if depth > 512 {
		return "", 0, errors.New("tree too deep")
	}
	if s.js.pos >= s.js.end || s.js.buf[s.js.pos] <= ' ' {
		if err := s.js.skipWS(); err != nil {
			return "", 0, err
		}
	}
	if s.js.buf[s.js.pos] != '{' {
		return "", 0, fmt.Errorf("expected { at %d", s.js.absOff())
	}

	if s.mode == 3 && depth > 0 {
		if id, subD, skipped, err := s.trySkipSubtree(parent, parentID, depth); err != nil {
			return "", 0, err
		} else if skipped {
			return id, subD, nil
		}
	}

	start := s.js.absOff()
	s.js.pos++
	s.count++
	pos := s.count
	if s.mode == 3 {
		s.expectedPos = pos + 1
	}

	var left, right int64
	var id, name, kind string
	var children []string
	var maxChildDepth uint16

	h := s.getHasher(depth)
	h.Reset()
	ds := s.getNodeDup(depth)
	ds.Reset()

	c, err := s.js.peekByte()
	if err != nil {
		return "", 0, err
	}
	if c != '}' {
		for {
			kBytes, err := s.js.readStringDecoded(s.keyBuf)
			if err != nil {
				return "", 0, err
			}
			s.keyBuf = kBytes
			if !ds.InsertBytes(kBytes) {
				return "", 0, errors.New("duplicate key")
			}
			if err := s.js.expectByte(':'); err != nil {
				return "", 0, err
			}
			h.WriteKey(kBytes)
			if len(kBytes) == 8 && string(kBytes) == "children" {
				if err := s.js.expectByte('['); err != nil {
					return "", 0, err
				}
				left = s.js.absOff()
				children = []string{}
				cc, err := s.js.peekByte()
				if err != nil {
					return "", 0, err
				}
				if cc != ']' {
					if s.parPages && depth == 0 && s.mode == 2 {
						children, maxChildDepth, err = s.scanPagesParallel(pos)
						if err != nil {
							return "", 0, err
						}
					} else {
						for {
							childID, childDepth, err := s.scanNode(pos, id, depth+1)
							if err != nil {
								return "", 0, err
							}
							if childDepth+1 > maxChildDepth {
								maxChildDepth = childDepth + 1
							}
							children = append(children, childID)
							nc, err := s.js.peekByte()
							if err != nil {
								return "", 0, err
							}
							if nc == ',' {
								s.js.pos++
								continue
							}
							if nc == ']' {
								break
							}
							return "", 0, errors.New("expected , or ]")
						}
					}
				}
				right = s.js.absOff()
				s.js.pos++
				var cbuf []byte
				cbuf = append(cbuf, '[')
				for i, cid := range children {
					if i > 0 {
						cbuf = append(cbuf, ',')
					}
					cbuf = appendJSONString(cbuf, cid)
				}
				cbuf = append(cbuf, ']')
				h.Write(cbuf)
			} else {
				var capPtr *[]byte
				kTag := 0
				if len(kBytes) == 2 && kBytes[0] == 'i' && kBytes[1] == 'd' {
					kTag = 1
				} else if len(kBytes) == 4 {
					if string(kBytes) == "name" {
						kTag = 2
					} else if string(kBytes) == "type" {
						kTag = 3
					}
				}
				if kTag != 0 {
					s.valBuf = s.valBuf[:0]
					capPtr = &s.valBuf
				}
				if err := s.js.scanRawValue(h, capPtr, s.valDups); err != nil {
					return "", 0, err
				}
				if kTag != 0 {
					var dst *string
					switch kTag {
					case 1:
						dst = &id
					case 2:
						dst = &name
					case 3:
						dst = &kind
					}
					if err := parseRawString(s.valBuf, dst); err != nil {
						return "", 0, err
					}
				}
			}
			h.PutByte(0)
			nc, err := s.js.peekByte()
			if err != nil {
				return "", 0, err
			}
			if nc == ',' {
				s.js.pos++
				continue
			}
			if nc == '}' {
				break
			}
			return "", 0, fmt.Errorf("expected , or } at %d", s.js.absOff())
		}
	}
	s.js.pos++
	end := s.js.absOff()

	if id == "" || kind == "" || (depth == 0 && kind != "DOCUMENT") {
		return "", 0, errors.New("invalid node")
	}
	if left == 0 {
		left = end
		right = end
	}
	last := s.count
	sum := h.Sum(s.hashBuf[:0])

	if parent == 1 {
		s.pages = append(s.pages, pageInfo{ID: id, Name: name, Nodes: last - pos + 1})
	}

	switch s.mode {
	case 0:
		b := s.outBuf[:0]
		b = append(b, '[')
		b = strconv.AppendUint(b, uint64(pos), 10)
		b = append(b, ',')
		b = strconv.AppendUint(b, uint64(last), 10)
		b = append(b, ',')
		b = appendJSONString(b, id)
		b = append(b, ',')
		b = strconv.AppendUint(b, uint64(parent), 10)
		b = append(b, ',')
		b = appendJSONString(b, name)
		b = append(b, ',')
		b = appendJSONString(b, kind)
		b = append(b, ',', '"')
		var hexBuf [64]byte
		hn := hex.Encode(hexBuf[:], sum)
		b = append(b, hexBuf[:hn]...)
		b = append(b, '"', ',')
		b = strconv.AppendInt(b, start, 10)
		b = append(b, ',')
		b = strconv.AppendInt(b, left, 10)
		b = append(b, ',')
		b = strconv.AppendInt(b, right, 10)
		b = append(b, ',')
		b = strconv.AppendInt(b, end, 10)
		b = append(b, ',')
		if children == nil {
			b = append(b, "null"...)
		} else {
			b = append(b, '[')
			for i, cid := range children {
				if i > 0 {
					b = append(b, ',')
				}
				b = appendJSONString(b, cid)
			}
			b = append(b, ']')
		}
		b = append(b, ']', '\n')
		s.outBuf = b
		if _, err := s.bw.Write(b); err != nil {
			return "", 0, err
		}

	case 1:
		var chBytes []byte
		hasCh := uint8(0)
		if children != nil {
			hasCh = 1
			chBytes = make([]byte, 0, len(children)*8+2)
			chBytes = append(chBytes, '[')
			for i, cid := range children {
				if i > 0 {
					chBytes = append(chBytes, ',')
				}
				chBytes = appendJSONString(chBytes, cid)
			}
			chBytes = append(chBytes, ']')
		}
		var hdr [64]byte
		hdr[0] = 1
		hdr[1] = byte(len(sum))
		hdr[2] = hasCh
		binary.LittleEndian.PutUint32(hdr[4:8], pos)
		binary.LittleEndian.PutUint32(hdr[8:12], last)
		binary.LittleEndian.PutUint32(hdr[12:16], parent)
		binary.LittleEndian.PutUint64(hdr[16:24], uint64(start))
		binary.LittleEndian.PutUint64(hdr[24:32], uint64(left))
		binary.LittleEndian.PutUint64(hdr[32:40], uint64(right))
		binary.LittleEndian.PutUint64(hdr[40:48], uint64(end))
		binary.LittleEndian.PutUint32(hdr[48:52], uint32(len(id)))
		binary.LittleEndian.PutUint32(hdr[52:56], uint32(len(name)))
		binary.LittleEndian.PutUint32(hdr[56:60], uint32(len(kind)))
		binary.LittleEndian.PutUint32(hdr[60:64], uint32(len(chBytes)))
		s.bw.Write(hdr[:64])
		s.bw.Write(sum)
		s.bw.WriteString(id)
		s.bw.WriteString(name)
		s.bw.WriteString(kind)
		if len(chBytes) > 0 {
			s.bw.Write(chBytes)
		}

	case 2:
		idOff, idLen := s.appendStr(&s.fullIdx.Strings, id)
		nmOff, nmLen := s.appendStr(&s.fullIdx.Strings, name)
		kdOff, kdLen := s.internKind(&s.fullIdx.Strings, s.kindPool, kind)
		chOff, chLen := s.appendChildJSON(&s.fullIdx.Children, children)
		rec := NodeRec{
			Pos: pos, EndPos: last, Parent: parent,
			IDOff: idOff, IDLen: idLen, NameOff: nmOff, NameLen: nmLen,
			KindOff: kdOff, KindLen: kdLen, ChildOff: chOff, ChildLen: chLen,
			Start: start, PrefixEnd: left, SuffixStart: right, Stop: end, SubtreeDepth: maxChildDepth,
		}
		copy(rec.Hash[:], sum)
		s.fullIdx.Nodes = append(s.fullIdx.Nodes, rec)

	case 3:
		prior := s.baseIdx.LookupID(id)
		var shift int64
		if prior != nil {
			s.baseSeen[prior.Pos] = true
			shift = start - prior.Start
		}
		if !s.structural && (prior == nil || prior.Pos != pos || prior.EndPos != last || prior.Parent != parent) {
			s.switchToStructural()
		}
		var baseParentID string
		if prior != nil && prior.Parent != 0 {
			baseParentID = s.baseIdx.IDStr(&s.baseIdx.Nodes[prior.Parent-1])
		}
		hashSame := prior != nil && bytes.Equal(sum, prior.Hash[:s.hashLen])
		offsetsSame := prior != nil && left == prior.PrefixEnd+shift && right == prior.SuffixStart+shift && end == prior.Stop+shift
		parentMoved := prior != nil && parentID != baseParentID

		if prior == nil || !hashSame || parentMoved {
			var bpos uint32
			if prior != nil {
				bpos = prior.Pos
			}
			s.changesBase = append(s.changesBase, ChangeBaseRec{ID: id, Pos: pos, BasePos: bpos, Moved: parentMoved})
		}

		if prior != nil && hashSame && offsetsSame {
			if s.structural {
				if last-pos == prior.EndPos-prior.Pos && pos == last {
					s.spans = append(s.spans, SpanRec{Pos: pos, EndPos: last, BasePos: prior.Pos, BaseEnd: prior.Pos, Shift: shift, RootParent: parent})
					return id, maxChildDepth, nil
				}
			} else {
				s.shiftsArr[pos] = shift
				return id, maxChildDepth, nil
			}
		}

		if !s.structural {
			s.shiftsArr[pos] = shift
		}
		s.overridesCt++
		if s.maxOvLimit > 0 && s.overridesCt > s.maxOvLimit {
			return "", 0, errNewBase
		}
		idOff, idLen := s.appendStr(&s.ovStrings, id)
		nmOff, nmLen := s.appendStr(&s.ovStrings, name)
		kdOff, kdLen := s.internKind(&s.ovStrings, s.ovKindPool, kind)
		chOff, chLen := s.appendChildJSON(&s.ovChildren, children)
		rec := NodeRec{
			Pos: pos, EndPos: last, Parent: parent,
			IDOff: idOff, IDLen: idLen, NameOff: nmOff, NameLen: nmLen,
			KindOff: kdOff, KindLen: kdLen, ChildOff: chOff, ChildLen: chLen,
			Start: start, PrefixEnd: left, SuffixStart: right, Stop: end, SubtreeDepth: maxChildDepth,
		}
		copy(rec.Hash[:], sum)
		s.overrides = append(s.overrides, rec)
	}

	return id, maxChildDepth, nil
}

func parseRawString(raw []byte, dst *string) error {
	if len(raw) >= 2 && raw[0] == '"' && raw[len(raw)-1] == '"' && bytes.IndexByte(raw, '\\') < 0 {
		*dst = string(raw[1 : len(raw)-1])
		return nil
	}
	return json.Unmarshal(raw, dst)
}

func (s *docScanner) scanDocument() (map[string]string, error) {
	s.initStacks()
	if err := s.js.expectByte('{'); err != nil {
		return nil, err
	}
	meta := map[string]string{}
	var topDup dupSet
	topDup.Reset()
	c, err := s.js.peekByte()
	if err != nil {
		return nil, err
	}
	if c != '}' {
		for {
			kBytes, err := s.js.readStringDecoded(s.keyBuf)
			if err != nil {
				return nil, err
			}
			s.keyBuf = kBytes
			if !topDup.InsertBytes(kBytes) {
				return nil, errors.New("duplicate top-level key")
			}
			if err := s.js.expectByte(':'); err != nil {
				return nil, err
			}
			k := string(kBytes)
			switch k {
			case "document":
				if s.count != 0 {
					return nil, errors.New("duplicate document")
				}
				if _, _, err := s.scanNode(0, "", 0); err != nil {
					return nil, err
				}
			case "version", "lastModified":
				v, err := s.js.readStringDecoded(s.valBuf)
				if err != nil {
					return nil, err
				}
				s.valBuf = v
				meta[k] = string(v)
			default:
				if err := s.js.scanRawValue(nil, nil, s.valDups); err != nil {
					return nil, err
				}
			}
			nc, err := s.js.peekByte()
			if err != nil {
				return nil, err
			}
			if nc == ',' {
				s.js.pos++
				continue
			}
			if nc == '}' {
				break
			}
			return nil, errors.New("expected , or }")
		}
	}
	s.js.pos++
	if err := s.js.skipWS(); err != io.EOF || s.count == 0 {
		return nil, errors.New("incomplete or trailing input")
	}
	return meta, nil
}

// ============================================================================
// Section 8: Writing Full & Delta SQLite Databases from Go
// ============================================================================

const (
	ddlNodes     = `CREATE TABLE nodes(pos INTEGER PRIMARY KEY, endpos INTEGER, id TEXT NOT NULL, parent INTEGER, name TEXT, kind TEXT, hash BLOB, start INTEGER, prefix_end INTEGER, suffix_start INTEGER, stop INTEGER, children BLOB)`
	ddlNodeIDs   = `CREATE UNIQUE INDEX node_ids ON nodes(id)`
	ddlShifts    = `CREATE TABLE shifts(pos INTEGER PRIMARY KEY, delta INTEGER)`
	ddlSpans     = `CREATE TABLE spans(pos INTEGER PRIMARY KEY, endpos INTEGER, base_pos INTEGER, base_end INTEGER, shift INTEGER, root_parent INTEGER)`
	ddlSpansBase = `CREATE UNIQUE INDEX spans_base ON spans(base_pos)`
	ddlChanges   = `CREATE TABLE changes(seq INTEGER PRIMARY KEY, data BLOB)`
)

func writeNodesTable(sw *sqlWriter, nodes []NodeRec, stringsBuf, childrenBuf []byte, hashLen int) error {
	var recBuf []byte
	var vals [12]sqlVal
	idx := 0
	_, err := sw.WriteTable("nodes", ddlNodes, func() (int64, []byte, bool) {
		if idx >= len(nodes) {
			return 0, nil, false
		}
		n := &nodes[idx]
		idx++
		vals[0] = svNull()
		vals[1] = svInt(int64(n.EndPos))
		vals[2] = svBytes(stringsBuf[n.IDOff : n.IDOff+n.IDLen])
		if n.Parent == 0 {
			vals[3] = svNull()
		} else {
			vals[3] = svInt(int64(n.Parent))
		}
		vals[4] = svBytes(stringsBuf[n.NameOff : n.NameOff+n.NameLen])
		vals[5] = svBytes(stringsBuf[n.KindOff : n.KindOff+n.KindLen])
		vals[6] = svBlob(n.Hash[:hashLen])
		vals[7] = svInt(n.Start)
		vals[8] = svInt(n.PrefixEnd)
		vals[9] = svInt(n.SuffixStart)
		vals[10] = svInt(n.Stop)
		if n.ChildLen == nullChild {
			vals[11] = svNull()
		} else {
			vals[11] = svBlob(childrenBuf[n.ChildOff : n.ChildOff+n.ChildLen])
		}
		recBuf = encodeSQLRecord(recBuf, vals[:])
		return int64(n.Pos), recBuf, true
	})
	if err != nil {
		return err
	}

	order := make([]int, len(nodes))
	for i := range order {
		order[i] = i
	}
	sort.Slice(order, func(i, j int) bool {
		a := &nodes[order[i]]
		b := &nodes[order[j]]
		cmp := bytes.Compare(stringsBuf[a.IDOff:a.IDOff+a.IDLen], stringsBuf[b.IDOff:b.IDOff+b.IDLen])
		if cmp != 0 {
			return cmp < 0
		}
		return a.Pos < b.Pos
	})
	var idxBuf []byte
	var ivals [2]sqlVal
	_, err = sw.WriteIndexSafe("node_ids", "nodes", ddlNodeIDs, len(order), func(i int) []byte {
		n := &nodes[order[i]]
		ivals[0] = svBytes(stringsBuf[n.IDOff : n.IDOff+n.IDLen])
		ivals[1] = svInt(int64(n.Pos))
		idxBuf = encodeSQLRecord(idxBuf, ivals[:])
		return idxBuf
	})
	return err
}

type indexParams struct {
	Raw      string `json:"raw"`
	OutDB    string `json:"outDb"`
	OutIdx   string `json:"outIdx"`
	Version  string `json:"version"`
	BaseDir  string `json:"baseDir"`
	BaseIdx  string `json:"baseIdx"`
	BaseRaw  string `json:"baseRaw"`
	DeltaIdx string `json:"deltaIdx"`
	SHA256   bool   `json:"sha256"`
}

func execIndex(p indexParams) (map[string]any, int, error) {
	if p.Raw == "" || p.OutDB == "" || p.Version == "" {
		return nil, 1, errors.New("missing required flags")
	}
	rm, err := openMmap(p.Raw)
	if err != nil {
		return nil, 1, err
	}
	defer rm.Close()
	fi, _ := rm.f.Stat()

	hashLen := 16
	if p.SHA256 {
		hashLen = 32
	}

	var js *jsonStream
	if rm.data != nil {
		js = newJSONSliceStream(rm.data, 0)
	} else {
		js = newJSONStream(rm.f, rm.f)
	}

	sc := &docScanner{
		js:      js,
		useSHA:  p.SHA256,
		hashLen: hashLen,
		pages:   []pageInfo{},
	}

	if p.BaseDir != "" || p.BaseIdx != "" {
		bIdxPath := p.BaseIdx
		if bIdxPath == "" {
			bIdxPath = filepath.Join(p.BaseDir, "index.idx")
		}
		baseIdx, err := globalCache.GetBase(bIdxPath)
		if err != nil {
			return nil, 2, errNewBase
		}
		bRawPath := p.BaseRaw
		if bRawPath == "" && p.BaseDir != "" {
			bRawPath = filepath.Join(p.BaseDir, "file.json")
		}
		var bm *mmapFile
		if bRawPath != "" {
			bm, err = openMmap(bRawPath)
			if err == nil {
				defer bm.Close()
			}
		}
		sc.useSHA = baseIdx.HashLen == 32
		sc.hashLen = baseIdx.HashLen
		sc.mode = 3
		sc.baseIdx = baseIdx
		if bm != nil {
			sc.baseFile = bm.f
			sc.baseMmap = bm.data
		}
		sc.cmpBufA = make([]byte, 64<<10)
		sc.cmpBufB = make([]byte, 64<<10)
		sc.expectedPos = 1
		sc.ovKindPool = make(map[string]struct{ off, ln uint32 }, 32)
		baseSize := len(baseIdx.Nodes)
		sc.shiftsArr = make([]int64, baseSize+1)
		for i := range sc.shiftsArr {
			sc.shiftsArr[i] = missingShift
		}
		sc.shiftsArr[0] = 0
		sc.baseSeen = make([]bool, baseSize+1)
		limit := uint32(baseSize) / 2
		if limit < 128 {
			limit = 128
		}
		sc.maxOvLimit = limit
	} else {
		sc.mode = 2
		sc.kindPool = make(map[string]struct{ off, ln uint32 }, 32)
		sc.fullIdx = &BinaryIndex{HashLen: hashLen}
		// Enable 2-core parallel page scanning for files >= 2 MiB
		if false && fi != nil && fi.Size() >= 2<<20 && runtime.GOMAXPROCS(0) >= 2 {
			sc.parPages = true
		}
	}

	meta, err := sc.scanDocument()
	if err == errNewBase {
		return nil, 2, errNewBase
	}
	if err != nil {
		return nil, 1, err
	}
	if meta["version"] != p.Version || sc.count == 0 {
		return nil, 1, errors.New("wrong version or incomplete file")
	}

	if sc.mode == 2 {
		nodes := sc.fullIdx.Nodes
		ordered := make([]NodeRec, len(nodes))
		for i := range nodes {
			ordered[nodes[i].Pos-1] = nodes[i]
		}
		sc.fullIdx.Nodes = ordered
		sc.fullIdx.Version = meta["version"]
		sc.fullIdx.LastModified = meta["lastModified"]
		sc.fullIdx.BuildHT()

		var wg sync.WaitGroup
		var errDB, errIdx error
		wg.Add(1)
		go func() {
			defer wg.Done()
			sw, e := newSQLWriter(p.OutDB)
			if e != nil {
				errDB = e
				return
			}
			if e := writeNodesTable(sw, sc.fullIdx.Nodes, sc.fullIdx.Strings, sc.fullIdx.Children, sc.hashLen); e != nil {
				sw.f.Close()
				errDB = e
				return
			}
			errDB = sw.Close()
		}()
		if p.OutIdx != "" {
			wg.Add(1)
			go func() {
				defer wg.Done()
				errIdx = sc.fullIdx.WriteFile(p.OutIdx)
			}()
		}
		wg.Wait()
		if errDB != nil {
			return nil, 1, errDB
		}
		if errIdx != nil {
			return nil, 1, errIdx
		}
		if p.OutIdx != "" {
			globalCache.PutBase(p.OutIdx, sc.fullIdx)
		}
		return map[string]any{
			"version":      meta["version"],
			"lastModified": meta["lastModified"],
			"indexMode":    "full",
			"reusedNodes":  0,
			"nodes":        sc.count,
			"pages":        sc.pages,
		}, 0, nil
	}

	// Delta finalization
	baseSize := uint32(len(sc.baseIdx.Nodes))
	maxOv := sc.count / 3
	if maxOv < 64 {
		maxOv = 64
	}
	if uint32(len(sc.overrides)) > maxOv {
		return nil, 2, errNewBase
	}
	if !sc.structural && sc.count != baseSize {
		return nil, 2, errNewBase
	}

	sort.Slice(sc.overrides, func(i, j int) bool { return sc.overrides[i].Pos < sc.overrides[j].Pos })
	for bp := uint32(1); bp <= baseSize; bp++ {
		if !sc.baseSeen[bp] {
			sc.changesBase = append(sc.changesBase, ChangeBaseRec{
				ID: sc.baseIdx.IDStr(&sc.baseIdx.Nodes[bp-1]), Pos: 0, BasePos: bp, Moved: false,
			})
		}
	}

	di := &DeltaIndex{
		HashLen:         sc.hashLen,
		NodeCount:       sc.count,
		Overrides:       sc.overrides,
		Strings:         sc.ovStrings,
		Children:        sc.ovChildren,
		ChangesFromBase: sc.changesBase,
	}
	var modeStr string
	if sc.structural {
		modeStr = "structural"
		di.Mode = 2
		sort.Slice(sc.spans, func(i, j int) bool { return sc.spans[i].Pos < sc.spans[j].Pos })
		di.Spans = sc.spans
	} else {
		modeStr = "sparse"
		di.Mode = 1
		var shifts []ShiftRec
		for i := uint32(1); i <= baseSize; i++ {
			if sc.shiftsArr[i] != sc.shiftsArr[i-1] {
				shifts = append(shifts, ShiftRec{Pos: i, Delta: sc.shiftsArr[i]})
			}
		}
		di.Shifts = shifts
	}

	sw, err := newSQLWriter(p.OutDB)
	if err != nil {
		return nil, 1, err
	}
	if err := writeNodesTable(sw, di.Overrides, di.Strings, di.Children, di.HashLen); err != nil {
		sw.f.Close()
		return nil, 1, err
	}
	if di.Mode == 1 {
		var recBuf []byte
		var vals [2]sqlVal
		i := 0
		if _, err := sw.WriteTable("shifts", ddlShifts, func() (int64, []byte, bool) {
			if i >= len(di.Shifts) {
				return 0, nil, false
			}
			sh := di.Shifts[i]
			i++
			vals[0] = svNull()
			vals[1] = svInt(sh.Delta)
			recBuf = encodeSQLRecord(recBuf, vals[:])
			return int64(sh.Pos), recBuf, true
		}); err != nil {
			sw.f.Close()
			return nil, 1, err
		}
	} else {
		var recBuf []byte
		var vals [6]sqlVal
		i := 0
		if _, err := sw.WriteTable("spans", ddlSpans, func() (int64, []byte, bool) {
			if i >= len(di.Spans) {
				return 0, nil, false
			}
			sp := di.Spans[i]
			i++
			vals[0] = svNull()
			vals[1] = svInt(int64(sp.EndPos))
			vals[2] = svInt(int64(sp.BasePos))
			vals[3] = svInt(int64(sp.BaseEnd))
			vals[4] = svInt(sp.Shift)
			if sp.RootParent == 0 {
				vals[5] = svNull()
			} else {
				vals[5] = svInt(int64(sp.RootParent))
			}
			recBuf = encodeSQLRecord(recBuf, vals[:])
			return int64(sp.Pos), recBuf, true
		}); err != nil {
			sw.f.Close()
			return nil, 1, err
		}
		order := make([]int, len(di.Spans))
		for k := range order {
			order[k] = k
		}
		sort.Slice(order, func(a, b int) bool { return di.Spans[order[a]].BasePos < di.Spans[order[b]].BasePos })
		var ibuf []byte
		var iv [2]sqlVal
		if _, err := sw.WriteIndexSafe("spans_base", "spans", ddlSpansBase, len(order), func(k int) []byte {
			sp := di.Spans[order[k]]
			iv[0] = svInt(int64(sp.BasePos))
			iv[1] = svInt(int64(sp.Pos))
			ibuf = encodeSQLRecord(ibuf, iv[:])
			return ibuf
		}); err != nil {
			sw.f.Close()
			return nil, 1, err
		}
	}
	if err := sw.Close(); err != nil {
		return nil, 1, err
	}
	if p.DeltaIdx != "" {
		if err := di.WriteFile(p.DeltaIdx); err != nil {
			return nil, 1, err
		}
		di.InitLookups()
		globalCache.PutDelta(p.DeltaIdx, di)
	}
	return map[string]any{
		"version":      meta["version"],
		"lastModified": meta["lastModified"],
		"indexMode":    modeStr,
		"reusedNodes":  int(sc.count) - len(di.Overrides),
		"nodes":        sc.count,
		"pages":        sc.pages,
	}, 0, nil
}

// ============================================================================
// Section 9: Raw-Field-Skip + Python-Exact JSON Diff & Canonical Serializer
// ============================================================================

type pyKind uint8

const (
	pyNull pyKind = iota
	pyBool
	pyInt
	pyBigInt
	pyFloat
	pyStr
	pyArray
	pyObject
)

type pyKV struct {
	k string
	v pyVal
}

type pyVal struct {
	kind pyKind
	b    bool
	i    int64
	f    float64
	s    string
	arr  []pyVal
	obj  []pyKV
}

type pyParser struct {
	b   []byte
	pos int
}

func (p *pyParser) skipWS() {
	b := p.b
	i := p.pos
	n := len(b)
	for i < n && (b[i] == ' ' || b[i] == '\n' || b[i] == '\r' || b[i] == '\t') {
		i++
	}
	p.pos = i
}

func (p *pyParser) skipRawVal() error {
	p.skipWS()
	if p.pos >= len(p.b) {
		return io.ErrUnexpectedEOF
	}
	b := p.b
	n := len(b)
	switch b[p.pos] {
	case '"':
		p.pos++
		for p.pos < n {
			c := b[p.pos]
			if c == '"' {
				p.pos++
				return nil
			}
			if c == '\\' {
				p.pos += 2
				continue
			}
			p.pos++
		}
		return io.ErrUnexpectedEOF
	case '{', '[':
		depth := 0
		for p.pos < n {
			c := b[p.pos]
			if c == '"' {
				p.pos++
				for p.pos < n {
					sc := b[p.pos]
					if sc == '"' {
						p.pos++
						break
					}
					if sc == '\\' {
						p.pos += 2
						continue
					}
					p.pos++
				}
				continue
			}
			if c == '{' || c == '[' {
				depth++
			} else if c == '}' || c == ']' {
				depth--
				if depth == 0 {
					p.pos++
					return nil
				}
			}
			p.pos++
		}
		return io.ErrUnexpectedEOF
	default:
		for p.pos < n {
			c := b[p.pos]
			if c == ',' || c == '}' || c == ']' || c == ' ' || c == '\n' || c == '\r' || c == '\t' {
				return nil
			}
			p.pos++
		}
		return nil
	}
}

type rawField struct {
	k   []byte
	raw []byte
}

var childrenKeyBytes = []byte("children")

func (p *pyParser) parseStrBytes() ([]byte, error) {
	if p.b[p.pos] != '"' {
		return nil, errors.New("expected string")
	}
	start := p.pos
	p.pos++
	hasEsc := false
	for p.pos < len(p.b) {
		c := p.b[p.pos]
		if c == '"' {
			p.pos++
			if !hasEsc {
				return p.b[start+1 : p.pos-1], nil
			}
			var s string
			err := json.Unmarshal(p.b[start:p.pos], &s)
			return []byte(s), err
		}
		if c == '\\' {
			hasEsc = true
			p.pos += 2
			continue
		}
		p.pos++
	}
	return nil, io.ErrUnexpectedEOF
}

// parseTopRawFields scans ONLY top-level keys and raw JSON value slices (ZERO heap allocs!).
func parseTopRawFields(buf []byte, children []byte, dst []rawField) ([]rawField, error) {
	dst = dst[:0]
	p := pyParser{b: buf}
	p.skipWS()
	if p.pos >= len(buf) || buf[p.pos] != '{' {
		return nil, errors.New("expected {")
	}
	p.pos++
	p.skipWS()
	if p.pos < len(buf) && buf[p.pos] != '}' {
		for {
			p.skipWS()
			k, err := p.parseStrBytes()
			if err != nil {
				return nil, err
			}
			p.skipWS()
			if p.pos >= len(buf) || buf[p.pos] != ':' {
				return nil, errors.New("expected :")
			}
			p.pos++
			p.skipWS()
			vs := p.pos
			if err := p.skipRawVal(); err != nil {
				return nil, err
			}
			ve := p.pos
			dst = append(dst, rawField{k: k, raw: buf[vs:ve]})
			p.skipWS()
			if p.pos < len(buf) && buf[p.pos] == ',' {
				p.pos++
				continue
			}
			if p.pos < len(buf) && buf[p.pos] == '}' {
				p.pos++
				break
			}
			return nil, errors.New("bad object")
		}
	}
	if children != nil {
		replaced := false
		for i := range dst {
			if bytes.Equal(dst[i].k, childrenKeyBytes) {
				dst[i].raw = children
				replaced = true
				break
			}
		}
		if !replaced {
			dst = append(dst, rawField{k: childrenKeyBytes, raw: children})
		}
	}
	for i := 1; i < len(dst); i++ {
		cur := dst[i]
		j := i - 1
		for j >= 0 && bytes.Compare(dst[j].k, cur.k) > 0 {
			dst[j+1] = dst[j]
			j--
		}
		dst[j+1] = cur
	}
	return dst, nil
}

func (p *pyParser) parseVal() (pyVal, error) {
	p.skipWS()
	if p.pos >= len(p.b) {
		return pyVal{}, io.ErrUnexpectedEOF
	}
	switch p.b[p.pos] {
	case 'n':
		p.pos += 4
		return pyVal{kind: pyNull}, nil
	case 't':
		p.pos += 4
		return pyVal{kind: pyBool, b: true}, nil
	case 'f':
		p.pos += 5
		return pyVal{kind: pyBool, b: false}, nil
	case '"':
		s, err := p.parseStr()
		return pyVal{kind: pyStr, s: s}, err
	case '[':
		p.pos++
		p.skipWS()
		var arr []pyVal
		if p.pos < len(p.b) && p.b[p.pos] == ']' {
			p.pos++
			return pyVal{kind: pyArray, arr: arr}, nil
		}
		for {
			v, err := p.parseVal()
			if err != nil {
				return pyVal{}, err
			}
			arr = append(arr, v)
			p.skipWS()
			if p.pos < len(p.b) && p.b[p.pos] == ',' {
				p.pos++
				continue
			}
			if p.pos < len(p.b) && p.b[p.pos] == ']' {
				p.pos++
				return pyVal{kind: pyArray, arr: arr}, nil
			}
			return pyVal{}, errors.New("bad array")
		}
	case '{':
		p.pos++
		p.skipWS()
		var kvs []pyKV
		if p.pos < len(p.b) && p.b[p.pos] == '}' {
			p.pos++
			return pyVal{kind: pyObject, obj: kvs}, nil
		}
		for {
			p.skipWS()
			k, err := p.parseStr()
			if err != nil {
				return pyVal{}, err
			}
			p.skipWS()
			if p.pos >= len(p.b) || p.b[p.pos] != ':' {
				return pyVal{}, errors.New("expected :")
			}
			p.pos++
			v, err := p.parseVal()
			if err != nil {
				return pyVal{}, err
			}
			kvs = append(kvs, pyKV{k: k, v: v})
			p.skipWS()
			if p.pos < len(p.b) && p.b[p.pos] == ',' {
				p.pos++
				continue
			}
			if p.pos < len(p.b) && p.b[p.pos] == '}' {
				p.pos++
				for i := 1; i < len(kvs); i++ {
					cur := kvs[i]
					j := i - 1
					for j >= 0 && kvs[j].k > cur.k {
						kvs[j+1] = kvs[j]
						j--
					}
					kvs[j+1] = cur
				}
				return pyVal{kind: pyObject, obj: kvs}, nil
			}
			return pyVal{}, errors.New("bad object")
		}
	default:
		return p.parseNum()
	}
}

func (p *pyParser) parseStr() (string, error) {
	if p.b[p.pos] != '"' {
		return "", errors.New("expected string")
	}
	start := p.pos
	p.pos++
	hasEsc := false
	for p.pos < len(p.b) {
		c := p.b[p.pos]
		if c == '"' {
			p.pos++
			if !hasEsc {
				return string(p.b[start+1 : p.pos-1]), nil
			}
			var s string
			err := json.Unmarshal(p.b[start:p.pos], &s)
			return s, err
		}
		if c == '\\' {
			hasEsc = true
			p.pos += 2
			continue
		}
		p.pos++
	}
	return "", io.ErrUnexpectedEOF
}

func (p *pyParser) parseNum() (pyVal, error) {
	start := p.pos
	isFloat := false
	if p.b[p.pos] == '-' {
		p.pos++
	}
	for p.pos < len(p.b) && p.b[p.pos] >= '0' && p.b[p.pos] <= '9' {
		p.pos++
	}
	if p.pos < len(p.b) && p.b[p.pos] == '.' {
		isFloat = true
		p.pos++
		for p.pos < len(p.b) && p.b[p.pos] >= '0' && p.b[p.pos] <= '9' {
			p.pos++
		}
	}
	if p.pos < len(p.b) && (p.b[p.pos] == 'e' || p.b[p.pos] == 'E') {
		isFloat = true
		p.pos++
		if p.pos < len(p.b) && (p.b[p.pos] == '+' || p.b[p.pos] == '-') {
			p.pos++
		}
		for p.pos < len(p.b) && p.b[p.pos] >= '0' && p.b[p.pos] <= '9' {
			p.pos++
		}
	}
	raw := string(p.b[start:p.pos])
	if isFloat {
		f, err := strconv.ParseFloat(raw, 64)
		return pyVal{kind: pyFloat, f: f}, err
	}
	i, err := strconv.ParseInt(raw, 10, 64)
	if err != nil {
		return pyVal{kind: pyBigInt, s: raw}, nil
	}
	return pyVal{kind: pyInt, i: i}, nil
}

func appendPyFloat(dst []byte, f float64) []byte {
	if f == 0 {
		if math.Signbit(f) {
			return append(dst, "-0.0"...)
		}
		return append(dst, "0.0"...)
	}
	abs := math.Abs(f)
	if abs < 1e-4 || abs >= 1e16 {
		return append(dst, strconv.FormatFloat(f, 'e', -1, 64)...)
	}
	s := strconv.FormatFloat(f, 'f', -1, 64)
	if strings.IndexByte(s, '.') < 0 {
		dst = append(dst, s...)
		return append(dst, ".0"...)
	}
	return append(dst, s...)
}

func appendPyVal(dst []byte, v *pyVal) []byte {
	switch v.kind {
	case pyNull:
		return append(dst, "null"...)
	case pyBool:
		if v.b {
			return append(dst, "true"...)
		}
		return append(dst, "false"...)
	case pyInt:
		return strconv.AppendInt(dst, v.i, 10)
	case pyBigInt:
		return append(dst, v.s...)
	case pyFloat:
		return appendPyFloat(dst, v.f)
	case pyStr:
		return appendJSONString(dst, v.s)
	case pyArray:
		dst = append(dst, '[')
		for i := range v.arr {
			if i > 0 {
				dst = append(dst, ',')
			}
			dst = appendPyVal(dst, &v.arr[i])
		}
		return append(dst, ']')
	case pyObject:
		dst = append(dst, '{')
		for i := range v.obj {
			if i > 0 {
				dst = append(dst, ',')
			}
			dst = appendJSONString(dst, v.obj[i].k)
			dst = append(dst, ':')
			dst = appendPyVal(dst, &v.obj[i].v)
		}
		return append(dst, '}')
	}
	return dst
}

func pyCanonicalEq(a, b *pyVal) bool {
	if a.kind != b.kind {
		return false
	}
	switch a.kind {
	case pyNull:
		return true
	case pyBool:
		return a.b == b.b
	case pyInt:
		return a.i == b.i
	case pyBigInt:
		return a.s == b.s
	case pyFloat:
		return math.Float64bits(a.f) == math.Float64bits(b.f)
	case pyStr:
		return a.s == b.s
	case pyArray:
		if len(a.arr) != len(b.arr) {
			return false
		}
		for i := range a.arr {
			if !pyCanonicalEq(&a.arr[i], &b.arr[i]) {
				return false
			}
		}
		return true
	case pyObject:
		if len(a.obj) != len(b.obj) {
			return false
		}
		for i := range a.obj {
			if a.obj[i].k != b.obj[i].k || !pyCanonicalEq(&a.obj[i].v, &b.obj[i].v) {
				return false
			}
		}
		return true
	}
	return false
}

func pyValueEq(a, b *pyVal) bool {
	if a.kind == b.kind {
		switch a.kind {
		case pyNull:
			return true
		case pyBool:
			return a.b == b.b
		case pyInt:
			return a.i == b.i
		case pyBigInt:
			return a.s == b.s
		case pyFloat:
			return a.f == b.f
		case pyStr:
			return a.s == b.s
		case pyArray:
			if len(a.arr) != len(b.arr) {
				return false
			}
			for i := range a.arr {
				if !pyValueEq(&a.arr[i], &b.arr[i]) {
					return false
				}
			}
			return true
		case pyObject:
			if len(a.obj) != len(b.obj) {
				return false
			}
			for i := range a.obj {
				if a.obj[i].k != b.obj[i].k || !pyValueEq(&a.obj[i].v, &b.obj[i].v) {
					return false
				}
			}
			return true
		}
	}
	toNum := func(v *pyVal) (int64, float64, bool, bool) {
		switch v.kind {
		case pyBool:
			if v.b {
				return 1, 1.0, true, true
			}
			return 0, 0.0, true, true
		case pyInt:
			return v.i, float64(v.i), true, true
		case pyFloat:
			return 0, v.f, false, true
		default:
			return 0, 0, false, false
		}
	}
	ai, af, aIsInt, aOk := toNum(a)
	bi, bf, bIsInt, bOk := toNum(b)
	if aOk && bOk {
		if aIsInt && bIsInt {
			return ai == bi
		}
		return af == bf
	}
	return false
}

func truncateRunes(s string, maxRunes int) string {
	if len(s) <= maxRunes {
		return s
	}
	n := 0
	for i := range s {
		if n == maxRunes {
			return s[:i]
		}
		n++
	}
	return s
}

func decodeUTF8Ignore(b []byte) string {
	if utf8.Valid(b) {
		return string(b)
	}
	out := make([]byte, 0, len(b))
	for len(b) > 0 {
		r, sz := utf8.DecodeRune(b)
		if r == utf8.RuneError && sz == 1 {
			b = b[1:]
			continue
		}
		out = append(out, b[:sz]...)
		b = b[sz:]
	}
	return string(out)
}

func appendBrief(dst []byte, v *pyVal, scratch []byte) ([]byte, []byte) {
	scratch = appendPyVal(scratch[:0], v)
	if len(scratch) < 512 {
		return append(dst, scratch...), scratch
	}
	sum := sha256.Sum256(scratch)
	prev := scratch
	if len(prev) > 100 {
		prev = prev[:100]
	}
	dst = append(dst, `{"bytes":`...)
	dst = strconv.AppendInt(dst, int64(len(scratch)), 10)
	dst = append(dst, `,"preview":`...)
	dst = appendJSONString(dst, decodeUTF8Ignore(prev))
	dst = append(dst, `,"sha256":"`...)
	var hx [64]byte
	hex.Encode(hx[:], sum[:])
	dst = append(dst, hx[:]...)
	dst = append(dst, `"}`...)
	return dst, scratch
}

func readNodeRaw(m *mmapFile, n *ResolvedNode, buf []byte) ([]byte, []byte, error) {
	pStart := n.Start + n.Displacement
	pLen := int(n.PrefixEnd - n.Start)
	sLen := 0
	if n.SuffixStart < n.Stop {
		sLen = int(n.Stop - n.SuffixStart)
	}
	if m.data != nil {
		if sLen == 0 {
			// ZERO-COPY slice directly from mmap!
			return m.data[pStart : pStart+int64(pLen)], buf, nil
		}
		total := pLen + sLen
		if cap(buf) < total {
			buf = make([]byte, total)
		} else {
			buf = buf[:total]
		}
		copy(buf[:pLen], m.data[pStart:pStart+int64(pLen)])
		sStart := n.SuffixStart + n.Displacement
		copy(buf[pLen:], m.data[sStart:sStart+int64(sLen)])
		return buf, buf, nil
	}
	total := pLen + sLen
	if cap(buf) < total {
		buf = make([]byte, total)
	} else {
		buf = buf[:total]
	}
	if _, err := m.f.ReadAt(buf[:pLen], pStart); err != nil && err != io.EOF {
		return nil, buf, err
	}
	if sLen > 0 {
		if _, err := m.f.ReadAt(buf[pLen:], n.SuffixStart+n.Displacement); err != nil && err != io.EOF {
			return nil, buf, err
		}
	}
	return buf, buf, nil
}

func appendSummary(dst []byte, v *VersionView, n *ResolvedNode, pathCache map[uint32][]byte) []byte {
	if n == nil {
		return append(dst, "null"...)
	}
	dst = append(dst, `{"name":`...)
	dst = appendJSONString(dst, truncateRunes(n.Name, 200))
	dst = append(dst, `,"path":[`...)
	if n.Parent != 0 {
		if cached, ok := pathCache[n.Parent]; ok {
			dst = append(dst, cached...)
		} else {
			var parts [][2]string
			p := n.Parent
			for p != 0 {
				anc, ok := v.ByPos(p)
				if !ok {
					break
				}
				parts = append(parts, [2]string{anc.ID, truncateRunes(anc.Name, 100)})
				p = anc.Parent
			}
			var pb []byte
			for i := len(parts) - 1; i >= 0; i-- {
				if len(pb) > 0 {
					pb = append(pb, ',')
				}
				pb = append(pb, '[')
				pb = appendJSONString(pb, parts[i][0])
				pb = append(pb, ',')
				pb = appendJSONString(pb, parts[i][1])
				pb = append(pb, ']')
			}
			if len(pathCache) < 8192 {
				pathCache[n.Parent] = pb
			}
			dst = append(dst, pb...)
		}
	}
	dst = append(dst, `],"type":`...)
	dst = appendJSONString(dst, n.Kind)
	dst = append(dst, '}')
	return dst
}

// ============================================================================
// Section 10: `diff` Subcommand (Fast Raw-Field-Skip + Parallel Workers)
// ============================================================================

type posRange struct{ start, end uint32 }

func computeScope(v *VersionView, ids []string) []posRange {
	if len(ids) == 0 {
		root, ok := v.ByPos(1)
		if !ok {
			return nil
		}
		return []posRange{{1, root.EndPos}}
	}
	var raw []posRange
	for _, id := range ids {
		if n, ok := v.ByID(id); ok {
			raw = append(raw, posRange{n.Pos, n.EndPos})
		}
	}
	sort.Slice(raw, func(i, j int) bool { return raw[i].start < raw[j].start })
	var out []posRange
	for _, r := range raw {
		if len(out) == 0 || r.start > out[len(out)-1].end {
			out = append(out, r)
		}
	}
	return out
}

func inRanges(pos uint32, ranges []posRange) bool {
	for _, r := range ranges {
		if pos >= r.start && pos <= r.end {
			return true
		}
	}
	return false
}

type candItem struct {
	id    string
	moved bool
	oldOK bool
	newOK bool
	oldN  ResolvedNode
	newN  ResolvedNode
}

func sameFile(p1, p2 string) bool {
	i1, e1 := os.Stat(p1)
	i2, e2 := os.Stat(p2)
	return e1 == nil && e2 == nil && os.SameFile(i1, i2)
}

func findCandidates(va, vb *VersionView, rangesA, rangesB []posRange, shared bool) []candItem {
	if shared {
		idSet := make(map[string]struct{})
		if va.Delta != nil {
			for _, c := range va.Delta.ChangesFromBase {
				idSet[c.ID] = struct{}{}
			}
		}
		if vb.Delta != nil {
			for _, c := range vb.Delta.ChangesFromBase {
				idSet[c.ID] = struct{}{}
			}
		}
		var pass1, pass2 []candItem
		for id := range idSet {
			na, oka := va.ByID(id)
			nb, okb := vb.ByID(id)
			if !oka && !okb {
				continue
			}
			moved := false
			if oka && okb {
				pa, hasPA := va.ParentID(na.Parent)
				pb, hasPB := vb.ParentID(nb.Parent)
				moved = (hasPA != hasPB) || (pa != pb)
				if !moved && bytes.Equal(na.Hash, nb.Hash) {
					continue
				}
			}
			inA := oka && inRanges(na.Pos, rangesA)
			inB := okb && inRanges(nb.Pos, rangesB)
			if inA {
				pass1 = append(pass1, candItem{id: id, moved: moved, oldOK: oka, newOK: okb, oldN: na, newN: nb})
			} else if inB {
				pass2 = append(pass2, candItem{id: id, moved: moved, oldOK: oka, newOK: okb, oldN: na, newN: nb})
			}
		}
		sort.Slice(pass1, func(i, j int) bool { return pass1[i].oldN.Pos < pass1[j].oldN.Pos })
		sort.Slice(pass2, func(i, j int) bool { return pass2[i].newN.Pos < pass2[j].newN.Pos })
		return append(pass1, pass2...)
	}

	// Fast direct scan for independent full indexes with seenB bitset (zero HT lookups in Pass 2 when full!)
	if va.Delta == nil && vb.Delta == nil {
		baseA := va.Base
		baseB := vb.Base
		hLen := baseA.HashLen
		if baseB.HashLen != hLen {
			hLen = 0
		}
		fullA := len(rangesA) > 0 && rangesA[0].start == 1 && rangesA[0].end == uint32(len(baseA.Nodes))
		var seenB []bool
		var matchedB int
		if fullA {
			seenB = make([]bool, len(baseB.Nodes)+1)
		}
		var out []candItem
		for _, r := range rangesA {
			for pos := r.start; pos <= r.end; pos++ {
				na := &baseA.Nodes[pos-1]
				idB := baseA.IDBytes(na)
				// Fast positional hint: if same pos has same ID, skip hash table lookup!
				var nb *NodeRec
				if int(pos) <= len(baseB.Nodes) {
					cand := &baseB.Nodes[pos-1]
					if bytes.Equal(baseB.IDBytes(cand), idB) {
						nb = cand
					}
				}
				if nb == nil {
					nb = baseB.LookupIDBytes(idB)
				}
				if nb == nil {
					out = append(out, candItem{id: string(idB), oldOK: true, oldN: va.resolveFromBase(na, na.Pos, na.EndPos, na.Parent, 0)})
					continue
				}
				if fullA {
					seenB[nb.Pos] = true
					matchedB++
				}
				hashSame := hLen > 0 && bytes.Equal(na.Hash[:hLen], nb.Hash[:hLen])
				moved := false
				if (na.Parent == 0) != (nb.Parent == 0) {
					moved = true
				} else if na.Parent != 0 {
					pa := baseA.IDBytes(&baseA.Nodes[na.Parent-1])
					pb := baseB.IDBytes(&baseB.Nodes[nb.Parent-1])
					moved = !bytes.Equal(pa, pb)
				}
				if moved || !hashSame {
					out = append(out, candItem{
						id: string(idB), moved: moved, oldOK: true, newOK: true,
						oldN: va.resolveFromBase(na, na.Pos, na.EndPos, na.Parent, 0),
						newN: vb.resolveFromBase(nb, nb.Pos, nb.EndPos, nb.Parent, 0),
					})
				}
			}
		}
		if fullA && matchedB == len(baseB.Nodes) {
			return out
		}
		for _, r := range rangesB {
			for pos := r.start; pos <= r.end; pos++ {
				if fullA && seenB[pos] {
					continue
				}
				nb := &baseB.Nodes[pos-1]
				idB := baseB.IDBytes(nb)
				if fullA {
					out = append(out, candItem{id: string(idB), newOK: true, newN: vb.resolveFromBase(nb, nb.Pos, nb.EndPos, nb.Parent, 0)})
					continue
				}
				na := baseA.LookupIDBytes(idB)
				if na == nil {
					out = append(out, candItem{id: string(idB), newOK: true, newN: vb.resolveFromBase(nb, nb.Pos, nb.EndPos, nb.Parent, 0)})
					continue
				}
				if inRanges(na.Pos, rangesA) {
					continue
				}
				hashSame := hLen > 0 && bytes.Equal(na.Hash[:hLen], nb.Hash[:hLen])
				moved := false
				if (na.Parent == 0) != (nb.Parent == 0) {
					moved = true
				} else if na.Parent != 0 {
					pa := baseA.IDBytes(&baseA.Nodes[na.Parent-1])
					pb := baseB.IDBytes(&baseB.Nodes[nb.Parent-1])
					moved = !bytes.Equal(pa, pb)
				}
				if moved || !hashSame {
					out = append(out, candItem{
						id: string(idB), moved: moved, oldOK: true, newOK: true,
						oldN: va.resolveFromBase(na, na.Pos, na.EndPos, na.Parent, 0),
						newN: vb.resolveFromBase(nb, nb.Pos, nb.EndPos, nb.Parent, 0),
					})
				}
			}
		}
		return out
	}

	var out []candItem
	for _, r := range rangesA {
		for pos := r.start; pos <= r.end; pos++ {
			na, oka := va.ByPos(pos)
			if !oka {
				continue
			}
			nb, okb := vb.ByID(na.ID)
			if !okb {
				out = append(out, candItem{id: na.ID, oldOK: true, oldN: na})
				continue
			}
			pa, hasPA := va.ParentID(na.Parent)
			pb, hasPB := vb.ParentID(nb.Parent)
			moved := (hasPA != hasPB) || (pa != pb)
			if moved || !bytes.Equal(na.Hash, nb.Hash) {
				out = append(out, candItem{id: na.ID, moved: moved, oldOK: true, newOK: true, oldN: na, newN: nb})
			}
		}
	}
	fullA := len(rangesA) > 0 && rangesA[0].start == 1 && rangesA[0].end == va.Count()
	for _, r := range rangesB {
		for pos := r.start; pos <= r.end; pos++ {
			nb, okb := vb.ByPos(pos)
			if !okb {
				continue
			}
			na, oka := va.ByID(nb.ID)
			if !oka {
				out = append(out, candItem{id: nb.ID, newOK: true, newN: nb})
				continue
			}
			if fullA || inRanges(na.Pos, rangesA) {
				continue
			}
			pa, hasPA := va.ParentID(na.Parent)
			pb, hasPB := vb.ParentID(nb.Parent)
			moved := (hasPA != hasPB) || (pa != pb)
			if moved || !bytes.Equal(na.Hash, nb.Hash) {
				out = append(out, candItem{id: nb.ID, moved: moved, oldOK: true, newOK: true, oldN: na, newN: nb})
			}
		}
	}
	return out
}

type diffResult struct {
	kind uint8
	data []byte
}

type diffWorkerState struct {
	bufA, bufB, out, scratch, fields []byte
	rfA, rfB                         []rawField
	pCacheA, pCacheB                 map[uint32][]byte
}

func (ws *diffWorkerState) eval(c *candItem, va, vb *VersionView, fa, fb *mmapFile) (diffResult, error) {
	var kind uint8
	var kindStr string
	if !c.oldOK {
		kind = 1
		kindStr = "added"
	} else if !c.newOK {
		kind = 2
		kindStr = "removed"
	} else {
		kind = 3
		kindStr = "modified"
	}

	hasFields := false
	if c.oldOK && c.newOK {
		var rawA, rawB []byte
		var err error
		rawA, ws.bufA, err = readNodeRaw(fa, &c.oldN, ws.bufA)
		if err != nil {
			return diffResult{}, err
		}
		rawB, ws.bufB, err = readNodeRaw(fb, &c.newN, ws.bufB)
		if err != nil {
			return diffResult{}, err
		}
		ws.rfA, err = parseTopRawFields(rawA, c.oldN.Children, ws.rfA)
		if err != nil {
			return diffResult{}, err
		}
		ws.rfB, err = parseTopRawFields(rawB, c.newN.Children, ws.rfB)
		if err != nil {
			return diffResult{}, err
		}

		ws.fields = append(ws.fields[:0], '{')
		anyCanonicalDiff := false
		first := true
		nullV := pyVal{kind: pyNull}
		i, j := 0, 0
		for i < len(ws.rfA) || j < len(ws.rfB) {
			var key []byte
			var uRaw, vRaw []byte
			inU, inV := false, false
			cmp := 0
			if i < len(ws.rfA) && j < len(ws.rfB) {
				cmp = bytes.Compare(ws.rfA[i].k, ws.rfB[j].k)
			}
			if j >= len(ws.rfB) || (i < len(ws.rfA) && cmp < 0) {
				key = ws.rfA[i].k
				uRaw = ws.rfA[i].raw
				inU = true
				i++
			} else if i >= len(ws.rfA) || cmp > 0 {
				key = ws.rfB[j].k
				vRaw = ws.rfB[j].raw
				inV = true
				j++
			} else {
				key = ws.rfA[i].k
				uRaw = ws.rfA[i].raw
				vRaw = ws.rfB[j].raw
				inU, inV = true, true
				i++
				j++
				if bytes.Equal(uRaw, vRaw) {
					continue
				}
			}
			// Parse ONLY the differing field!
			var uv, vv pyVal
			if inU {
				up := pyParser{b: uRaw}
				uv, err = up.parseVal()
				if err != nil {
					return diffResult{}, err
				}
			} else {
				uv = nullV
			}
			if inV {
				vp := pyParser{b: vRaw}
				vv, err = vp.parseVal()
				if err != nil {
					return diffResult{}, err
				}
			} else {
				vv = nullV
			}
			if inU && inV && pyCanonicalEq(&uv, &vv) {
				continue
			}
			anyCanonicalDiff = true
			if inU && inV && pyValueEq(&uv, &vv) {
				continue
			}
			if !first {
				ws.fields = append(ws.fields, ',')
			}
			first = false
			ws.fields = appendJSONString(ws.fields, string(key))
			ws.fields = append(ws.fields, ':', '[')
			ws.fields, ws.scratch = appendBrief(ws.fields, &uv, ws.scratch)
			ws.fields = append(ws.fields, ',')
			ws.fields, ws.scratch = appendBrief(ws.fields, &vv, ws.scratch)
			ws.fields = append(ws.fields, ']')
		}
		if !c.moved && !anyCanonicalDiff {
			return diffResult{kind: 0}, nil
		}
		ws.fields = append(ws.fields, '}')
		hasFields = true
	}

	ws.out = ws.out[:0]
	ws.out = append(ws.out, `{"after":`...)
	if c.newOK {
		ws.out = appendSummary(ws.out, vb, &c.newN, ws.pCacheB)
	} else {
		ws.out = append(ws.out, "null"...)
	}
	ws.out = append(ws.out, `,"before":`...)
	if c.oldOK {
		ws.out = appendSummary(ws.out, va, &c.oldN, ws.pCacheA)
	} else {
		ws.out = append(ws.out, "null"...)
	}
	ws.out = append(ws.out, `,"change":"`...)
	ws.out = append(ws.out, kindStr...)
	ws.out = append(ws.out, '"')
	if hasFields {
		ws.out = append(ws.out, `,"fields":`...)
		ws.out = append(ws.out, ws.fields...)
	}
	ws.out = append(ws.out, `,"id":`...)
	ws.out = appendJSONString(ws.out, c.id)
	ws.out = append(ws.out, '}')

	cp := make([]byte, len(ws.out))
	copy(cp, ws.out)
	return diffResult{kind: kind, data: cp}, nil
}

type diffParams struct {
	DirA string   `json:"a"`
	DirB string   `json:"b"`
	Out  string   `json:"out"`
	IDs  []string `json:"ids"`
}

func execDiff(p diffParams) (map[string]any, int, error) {
	shared := sameFile(filepath.Join(p.DirA, "index.idx"), filepath.Join(p.DirB, "index.idx"))
	va, err := OpenVersionViewCached(p.DirA)
	if err != nil {
		return nil, 1, err
	}
	var vb *VersionView
	if shared {
		var deltaB *DeltaIndex
		dpath := filepath.Join(p.DirB, "delta.idx")
		if _, err := os.Stat(dpath); err == nil {
			deltaB, err = globalCache.GetDelta(dpath)
			if err != nil {
				return nil, 1, err
			}
		}
		vb = &VersionView{Base: va.Base, Delta: deltaB}
	} else {
		vb, err = OpenVersionViewCached(p.DirB)
		if err != nil {
			return nil, 1, err
		}
	}

	for _, id := range p.IDs {
		_, oka := va.ByID(id)
		_, okb := vb.ByID(id)
		if !oka && !okb {
			return nil, 3, errors.New("unknown scope")
		}
	}
	rangesA := computeScope(va, p.IDs)
	rangesB := computeScope(vb, p.IDs)
	var covA, covB uint32
	for _, r := range rangesA {
		covA += r.end - r.start + 1
	}
	for _, r := range rangesB {
		covB += r.end - r.start + 1
	}

	cands := findCandidates(va, vb, rangesA, rangesB, shared)
	var fa, fb *mmapFile
	if len(cands) >= 512 {
		fa, err = openMmap(filepath.Join(p.DirA, "file.json"))
		if err != nil {
			return nil, 1, err
		}
		defer fa.Close()
		fb, err = openMmap(filepath.Join(p.DirB, "file.json"))
		if err != nil {
			return nil, 1, err
		}
		defer fb.Close()
	} else {
		f1, err := os.Open(filepath.Join(p.DirA, "file.json"))
		if err != nil {
			return nil, 1, err
		}
		fa = &mmapFile{f: f1}
		defer fa.Close()
		f2, err := os.Open(filepath.Join(p.DirB, "file.json"))
		if err != nil {
			return nil, 1, err
		}
		fb = &mmapFile{f: f2}
		defer fb.Close()
	}

	results := make([]diffResult, len(cands))
	workers := runtime.GOMAXPROCS(0)
	if workers > 2 {
		workers = 2
	}
	if len(cands) < 128 || workers <= 1 {
		ws := &diffWorkerState{
			pCacheA: make(map[uint32][]byte, 256),
			pCacheB: make(map[uint32][]byte, 256),
		}
		for i := range cands {
			r, err := ws.eval(&cands[i], va, vb, fa, fb)
			if err != nil {
				return nil, 1, err
			}
			results[i] = r
		}
	} else {
		var wg sync.WaitGroup
		var firstErr error
		var errMu sync.Mutex
		chunk := (len(cands) + workers - 1) / workers
		for w := 0; w < workers; w++ {
			lo := w * chunk
			hi := lo + chunk
			if hi > len(cands) {
				hi = len(cands)
			}
			if lo >= hi {
				continue
			}
			wg.Add(1)
			go func(lo, hi int) {
				defer wg.Done()
				ws := &diffWorkerState{
					pCacheA: make(map[uint32][]byte, 256),
					pCacheB: make(map[uint32][]byte, 256),
				}
				for i := lo; i < hi; i++ {
					r, e := ws.eval(&cands[i], va, vb, fa, fb)
					if e != nil {
						errMu.Lock()
						if firstErr == nil {
							firstErr = e
						}
						errMu.Unlock()
						return
					}
					results[i] = r
				}
			}(lo, hi)
		}
		wg.Wait()
		if firstErr != nil {
			return nil, 1, firstErr
		}
	}

	sw, err := newSQLWriter(p.Out)
	if err != nil {
		return nil, 1, err
	}
	var added, removed, modified int
	var seq int64
	idx := 0
	var recBuf []byte
	var vals [2]sqlVal
	if _, err := sw.WriteTable("changes", ddlChanges, func() (int64, []byte, bool) {
		for idx < len(results) {
			r := &results[idx]
			idx++
			if r.kind == 0 {
				continue
			}
			switch r.kind {
			case 1:
				added++
			case 2:
				removed++
			case 3:
				modified++
			}
			seq++
			vals[0] = svNull()
			vals[1] = svBlob(r.data)
			recBuf = encodeSQLRecord(recBuf, vals[:])
			return seq, recBuf, true
		}
		return 0, nil, false
	}); err != nil {
		sw.f.Close()
		return nil, 1, err
	}
	if err := sw.Close(); err != nil {
		return nil, 1, err
	}

	scopeOut := p.IDs
	if scopeOut == nil {
		scopeOut = []string{}
	}
	return map[string]any{
		"added":    added,
		"removed":  removed,
		"modified": modified,
		"coverage": []uint32{covA, covB},
		"scope":    scopeOut,
		"complete": true,
	}, 0, nil
}

// ============================================================================
// Section 11: Fast Zero-Reflection Row Parser for `filter` & `aggregate`
// ============================================================================

type parsedChangeMeta struct {
	id         string
	change     string
	afterSide  bool
	nodeName   string
	nodeType   string
	beforePath [][2]string
	afterPath  [][2]string
}

func parseSummaryInto(p *pyParser, outName, outType *string, outPath *[][2]string) (bool, error) {
	p.skipWS()
	if p.pos < len(p.b) && p.b[p.pos] == 'n' {
		p.pos += 4
		return false, nil
	}
	if p.pos >= len(p.b) || p.b[p.pos] != '{' {
		return false, errors.New("expected {")
	}
	p.pos++
	for {
		p.skipWS()
		if p.pos < len(p.b) && p.b[p.pos] == '}' {
			p.pos++
			return true, nil
		}
		k, err := p.parseStr()
		if err != nil {
			return false, err
		}
		p.skipWS()
		p.pos++ // ':'
		p.skipWS()
		switch k {
		case "name":
			s, err := p.parseStr()
			if err != nil {
				return false, err
			}
			if outName != nil {
				*outName = s
			}
		case "type":
			s, err := p.parseStr()
			if err != nil {
				return false, err
			}
			if outType != nil {
				*outType = s
			}
		case "path":
			if p.b[p.pos] != '[' {
				return false, errors.New("expected [")
			}
			p.pos++
			*outPath = (*outPath)[:0]
			for {
				p.skipWS()
				if p.b[p.pos] == ']' {
					p.pos++
					break
				}
				if p.b[p.pos] != '[' {
					return false, errors.New("expected [")
				}
				p.pos++
				p.skipWS()
				pid, err := p.parseStr()
				if err != nil {
					return false, err
				}
				p.skipWS()
				p.pos++ // ','
				p.skipWS()
				pname, err := p.parseStr()
				if err != nil {
					return false, err
				}
				p.skipWS()
				p.pos++ // ']'
				*outPath = append(*outPath, [2]string{pid, pname})
				p.skipWS()
				if p.b[p.pos] == ',' {
					p.pos++
				}
			}
		default:
			if err := p.skipRawVal(); err != nil {
				return false, err
			}
		}
		p.skipWS()
		if p.pos < len(p.b) && p.b[p.pos] == ',' {
			p.pos++
		}
	}
}

func parseChangeRowFast(raw []byte, m *parsedChangeMeta, needBothPaths bool) error {
	m.id = ""
	m.change = ""
	m.afterSide = false
	m.nodeName = ""
	m.nodeType = ""
	m.beforePath = m.beforePath[:0]
	m.afterPath = m.afterPath[:0]
	p := pyParser{b: raw}
	p.skipWS()
	if p.pos >= len(raw) || raw[p.pos] != '{' {
		return errors.New("expected {")
	}
	p.pos++
	var bName, bType, aName, aType string
	var hasAfter bool
	for {
		p.skipWS()
		if p.pos < len(raw) && raw[p.pos] == '}' {
			break
		}
		k, err := p.parseStr()
		if err != nil {
			return err
		}
		p.skipWS()
		p.pos++ // ':'
		p.skipWS()
		switch k {
		case "after":
			ok, err := parseSummaryInto(&p, &aName, &aType, &m.afterPath)
			if err != nil {
				return err
			}
			hasAfter = ok
		case "before":
			if !hasAfter || needBothPaths {
				_, err := parseSummaryInto(&p, &bName, &bType, &m.beforePath)
				if err != nil {
					return err
				}
			} else {
				if err := p.skipRawVal(); err != nil {
					return err
				}
			}
		case "change":
			s, err := p.parseStr()
			if err != nil {
				return err
			}
			m.change = s
		case "id":
			s, err := p.parseStr()
			if err != nil {
				return err
			}
			m.id = s
		default:
			if err := p.skipRawVal(); err != nil {
				return err
			}
		}
		p.skipWS()
		if p.pos < len(raw) && raw[p.pos] == ',' {
			p.pos++
		}
	}
	if hasAfter {
		m.afterSide = true
		m.nodeName = aName
		m.nodeType = aType
	} else {
		m.afterSide = false
		m.nodeName = bName
		m.nodeType = bType
	}
	return nil
}

// ============================================================================
// Section 12: `filter` & `aggregate` Subcommands
// ============================================================================

type filterParams struct {
	DirA   string   `json:"a"`
	DirB   string   `json:"b"`
	Source string   `json:"source"`
	Out    string   `json:"out"`
	IDs    []string `json:"ids"`
}

func execFilter(p filterParams) (map[string]any, int, error) {
	var cov []uint32
	if p.DirA != "" && p.DirB != "" {
		va, err := OpenVersionViewCached(p.DirA)
		if err != nil {
			return nil, 1, err
		}
		var vb *VersionView
		if sameFile(filepath.Join(p.DirA, "index.idx"), filepath.Join(p.DirB, "index.idx")) {
			var db *DeltaIndex
			dp := filepath.Join(p.DirB, "delta.idx")
			if _, err := os.Stat(dp); err == nil {
				db, err = globalCache.GetDelta(dp)
				if err != nil {
					return nil, 1, err
				}
			}
			vb = &VersionView{Base: va.Base, Delta: db}
		} else {
			vb, err = OpenVersionViewCached(p.DirB)
			if err != nil {
				return nil, 1, err
			}
		}
		for _, id := range p.IDs {
			_, oka := va.ByID(id)
			_, okb := vb.ByID(id)
			if !oka && !okb {
				return nil, 3, errors.New("unknown scope")
			}
		}
		rangesA := computeScope(va, p.IDs)
		rangesB := computeScope(vb, p.IDs)
		var covA, covB uint32
		for _, r := range rangesA {
			covA += r.end - r.start + 1
		}
		for _, r := range rangesB {
			covB += r.end - r.start + 1
		}
		cov = []uint32{covA, covB}
	}
	sel := make(map[string]struct{}, len(p.IDs))
	needles := make([][]byte, 0, len(p.IDs))
	for _, id := range p.IDs {
		if id != "" {
			sel[id] = struct{}{}
			needles = append(needles, []byte(`"`+id+`"`))
		}
	}

	var matched [][]byte
	var added, removed, modified int
	var meta parsedChangeMeta
	err := ReadChangesTable(p.Source, func(data []byte) error {
		hit := false
		for _, nd := range needles {
			if bytes.Contains(data, nd) {
				hit = true
				break
			}
		}
		if !hit {
			return nil
		}
		if err := parseChangeRowFast(data, &meta, true); err != nil {
			return err
		}
		ok := false
		if _, found := sel[meta.id]; found {
			ok = true
		}
		if !ok {
			for _, pt := range meta.beforePath {
				if _, found := sel[pt[0]]; found {
					ok = true
					break
				}
			}
		}
		if !ok {
			for _, pt := range meta.afterPath {
				if _, found := sel[pt[0]]; found {
					ok = true
					break
				}
			}
		}
		if !ok {
			return nil
		}
		switch meta.change {
		case "added":
			added++
		case "removed":
			removed++
		case "modified":
			modified++
		}
		cp := make([]byte, len(data))
		copy(cp, data)
		matched = append(matched, cp)
		return nil
	})
	if err != nil {
		return nil, 1, err
	}

	sw, err := newSQLWriter(p.Out)
	if err != nil {
		return nil, 1, err
	}
	idx := 0
	var recBuf []byte
	var vals [2]sqlVal
	if _, err := sw.WriteTable("changes", ddlChanges, func() (int64, []byte, bool) {
		if idx >= len(matched) {
			return 0, nil, false
		}
		d := matched[idx]
		idx++
		vals[0] = svNull()
		vals[1] = svBlob(d)
		recBuf = encodeSQLRecord(recBuf, vals[:])
		return int64(idx), recBuf, true
	}); err != nil {
		sw.f.Close()
		return nil, 1, err
	}
	if err := sw.Close(); err != nil {
		return nil, 1, err
	}
	res := map[string]any{"added": added, "removed": removed, "modified": modified}
	if cov != nil {
		res["coverage"] = cov
		scopeOut := p.IDs
		if scopeOut == nil {
			scopeOut = []string{}
		}
		res["scope"] = scopeOut
		res["complete"] = true
	}
	return res, 0, nil
}

type groupKey struct {
	has  bool
	id   string
	name string
}

type groupEntry struct {
	k     groupKey
	count int
}

type hashingWriter struct {
	w io.Writer
	h hash.Hash
	n int64
}

func (hw *hashingWriter) Write(p []byte) (int, error) {
	n, err := hw.w.Write(p)
	if n > 0 {
		hw.h.Write(p[:n])
		hw.n += int64(n)
	}
	return n, err
}

func topGroups(m map[groupKey]int) map[string]any {
	list := make([]groupEntry, 0, len(m))
	total := 0
	for k, c := range m {
		list = append(list, groupEntry{k: k, count: c})
		total += c
	}
	sort.Slice(list, func(i, j int) bool {
		if list[i].count != list[j].count {
			return list[i].count > list[j].count
		}
		if list[i].k.id != list[j].k.id {
			return list[i].k.id < list[j].k.id
		}
		return list[i].k.name < list[j].k.name
	})
	limit := len(list)
	if limit > 30 {
		limit = 30
	}
	items := make([]map[string]any, limit)
	topSum := 0
	for i := 0; i < limit; i++ {
		topSum += list[i].count
		if list[i].k.has {
			items[i] = map[string]any{"id": list[i].k.id, "name": list[i].k.name, "count": list[i].count}
		} else {
			items[i] = map[string]any{"id": nil, "name": nil, "count": list[i].count}
		}
	}
	return map[string]any{
		"groups":           len(list),
		"truncated":        limit < len(list),
		"remainingChanges": total - topSum,
		"items":            items,
	}
}

type aggParams struct {
	DirA     string `json:"a"`
	DirB     string `json:"b"`
	DB       string `json:"db"`
	Out      string `json:"out"`
	Expected int    `json:"expected"`
}

func execAggregate(p aggParams) (map[string]any, error) {
	va, err := OpenVersionViewCached(p.DirA)
	if err != nil {
		return nil, err
	}
	var vb *VersionView
	if sameFile(filepath.Join(p.DirA, "index.idx"), filepath.Join(p.DirB, "index.idx")) {
		var db *DeltaIndex
		dp := filepath.Join(p.DirB, "delta.idx")
		if _, err := os.Stat(dp); err == nil {
			db, err = globalCache.GetDelta(dp)
			if err != nil {
				return nil, err
			}
		}
		vb = &VersionView{Base: va.Base, Delta: db}
	} else {
		vb, err = OpenVersionViewCached(p.DirB)
		if err != nil {
			return nil, err
		}
	}
	trees := [2]*VersionView{va, vb}
	kindCache := [2]map[string]string{make(map[string]string, 1024), make(map[string]string, 1024)}
	getKind := func(side int, nid string) string {
		if k, ok := kindCache[side][nid]; ok {
			return k
		}
		var k string
		if n, ok := trees[side].ByID(nid); ok {
			k = n.Kind
		}
		if len(kindCache[side]) < 16384 {
			kindCache[side][nid] = k
		}
		return k
	}

	outFile, err := os.Create(p.Out)
	if err != nil {
		return nil, err
	}
	defer outFile.Close()
	bw := bufio.NewWriterSize(outFile, 128<<10)
	hw := &hashingWriter{w: bw, h: sha256.New()}
	gz, err := gzip.NewWriterLevel(hw, gzip.BestSpeed)
	if err != nil {
		return nil, err
	}

	frames := make(map[groupKey]int)
	components := make(map[groupKey]int)
	kinds := make(map[string]int)
	types := make(map[string]int)
	totalRows := 0
	nl := []byte{'\n'}
	var meta parsedChangeMeta

	err = ReadChangesTable(p.DB, func(raw []byte) error {
		if err := parseChangeRowFast(raw, &meta, false); err != nil {
			return err
		}
		side := 0
		path := meta.beforePath
		if meta.afterSide {
			side = 1
			path = meta.afterPath
		}
		kinds[meta.change]++
		types[meta.nodeType]++
		totalRows++

		var frame, comp groupKey
		if meta.nodeType == "FRAME" {
			frame = groupKey{has: true, id: meta.id, name: truncateRunes(meta.nodeName, 100)}
		}
		if meta.nodeType == "COMPONENT" || meta.nodeType == "COMPONENT_SET" || meta.nodeType == "INSTANCE" {
			comp = groupKey{has: true, id: meta.id, name: truncateRunes(meta.nodeName, 100)}
		}
		if !frame.has || !comp.has {
			for i := len(path) - 1; i >= 0; i-- {
				pt := path[i]
				pk := getKind(side, pt[0])
				if !frame.has && pk == "FRAME" {
					frame = groupKey{has: true, id: pt[0], name: truncateRunes(pt[1], 100)}
				}
				if !comp.has && (pk == "COMPONENT" || pk == "COMPONENT_SET" || pk == "INSTANCE") {
					comp = groupKey{has: true, id: pt[0], name: truncateRunes(pt[1], 100)}
				}
				if frame.has && comp.has {
					break
				}
			}
		}
		frames[frame]++
		components[comp]++
		if _, err := gz.Write(raw); err != nil {
			return err
		}
		_, err := gz.Write(nl)
		return err
	})
	if err != nil {
		return nil, err
	}
	if err := gz.Close(); err != nil {
		return nil, err
	}
	if err := bw.Flush(); err != nil {
		return nil, err
	}
	if totalRows != p.Expected {
		return nil, errors.New("row count mismatch")
	}
	return map[string]any{
		"rows":        p.Expected,
		"byChange":    kinds,
		"byNodeType":  types,
		"byFrame":     topGroups(frames),
		"byComponent": topGroups(components),
		"sha256":      hex.EncodeToString(hw.h.Sum(nil)),
		"bytes":       hw.n,
	}, nil
}

// ============================================================================
// Section 13: Persistent `serve` Mode (Zero-Spawn JSON-RPC over stdin/stdout)
// ============================================================================

type rpcReq struct {
	Op     string          `json:"op"`
	Params json.RawMessage `json:"params"`
}

type rpcResp struct {
	OK     bool           `json:"ok"`
	Code   int            `json:"code"`
	Error  string         `json:"error,omitempty"`
	Result map[string]any `json:"result,omitempty"`
}

func runServe() error {
	sc := bufio.NewScanner(os.Stdin)
	sc.Buffer(make([]byte, 64<<10), 4<<20)
	bw := bufio.NewWriterSize(os.Stdout, 64<<10)
	enc := json.NewEncoder(bw)
	for sc.Scan() {
		line := sc.Bytes()
		if len(line) == 0 {
			continue
		}
		var req rpcReq
		var resp rpcResp
		if err := json.Unmarshal(line, &req); err != nil {
			resp = rpcResp{OK: false, Code: 1, Error: err.Error()}
		} else {
			switch req.Op {
			case "index":
				var p indexParams
				if err := json.Unmarshal(req.Params, &p); err != nil {
					resp = rpcResp{OK: false, Code: 1, Error: err.Error()}
				} else {
					res, code, err := execIndex(p)
					if err != nil {
						resp = rpcResp{OK: false, Code: code, Error: err.Error()}
					} else {
						resp = rpcResp{OK: true, Code: 0, Result: res}
					}
				}
			case "diff":
				var p diffParams
				if err := json.Unmarshal(req.Params, &p); err != nil {
					resp = rpcResp{OK: false, Code: 1, Error: err.Error()}
				} else {
					res, code, err := execDiff(p)
					if err != nil {
						resp = rpcResp{OK: false, Code: code, Error: err.Error()}
					} else {
						resp = rpcResp{OK: true, Code: 0, Result: res}
					}
				}
			case "filter":
				var p filterParams
				if err := json.Unmarshal(req.Params, &p); err != nil {
					resp = rpcResp{OK: false, Code: 1, Error: err.Error()}
				} else {
					res, code, err := execFilter(p)
					if err != nil {
						resp = rpcResp{OK: false, Code: code, Error: err.Error()}
					} else {
						resp = rpcResp{OK: true, Code: 0, Result: res}
					}
				}
			case "aggregate":
				var p aggParams
				if err := json.Unmarshal(req.Params, &p); err != nil {
					resp = rpcResp{OK: false, Code: 1, Error: err.Error()}
				} else {
					res, err := execAggregate(p)
					if err != nil {
						resp = rpcResp{OK: false, Code: 1, Error: err.Error()}
					} else {
						resp = rpcResp{OK: true, Code: 0, Result: res}
					}
				}
			default:
				resp = rpcResp{OK: false, Code: 1, Error: "unknown op"}
			}
		}
		if err := enc.Encode(&resp); err != nil {
			return err
		}
		if err := bw.Flush(); err != nil {
			return err
		}
	}
	return sc.Err()
}

// ============================================================================
// Section 14: CLI & Legacy Stream Entry Points
// ============================================================================

func runStream(binMode, useSHA bool) error {
	bw := bufio.NewWriterSize(os.Stdout, 256<<10)
	hashLen := 16
	if useSHA {
		hashLen = 32
	}
	mode := 0
	if binMode {
		mode = 1
	}
	sc := &docScanner{
		js:      newJSONStream(os.Stdin, nil),
		useSHA:  useSHA,
		hashLen: hashLen,
		mode:    mode,
		bw:      bw,
	}
	meta, err := sc.scanDocument()
	if err != nil {
		return err
	}
	mb, err := json.Marshal(meta)
	if err != nil {
		return err
	}
	if binMode {
		var hdr [5]byte
		hdr[0] = 2
		binary.LittleEndian.PutUint32(hdr[1:5], uint32(len(mb)))
		bw.Write(hdr[:])
		bw.Write(mb)
	} else {
		bw.Write(mb)
		bw.WriteByte('\n')
	}
	return bw.Flush()
}

func main() {
	args := os.Args[1:]
	if len(args) > 0 {
		switch args[0] {
		case "serve":
			if err := runServe(); err != nil {
				fmt.Fprintln(os.Stderr, err)
				os.Exit(1)
			}
			return
		case "index":
			var p indexParams
			for i := 1; i < len(args); i++ {
				switch args[i] {
				case "--raw":
					i++
					p.Raw = args[i]
				case "--out-db":
					i++
					p.OutDB = args[i]
				case "--out-idx":
					i++
					p.OutIdx = args[i]
				case "--version":
					i++
					p.Version = args[i]
				case "--base-dir":
					i++
					p.BaseDir = args[i]
				case "--delta-idx":
					i++
					p.DeltaIdx = args[i]
				case "--sha256":
					p.SHA256 = true
				}
			}
			res, code, err := execIndex(p)
			if err != nil {
				if code != 2 {
					fmt.Fprintln(os.Stderr, err)
				}
				os.Exit(code)
			}
			json.NewEncoder(os.Stdout).Encode(res)
			return
		case "diff":
			var p diffParams
			for i := 1; i < len(args); i++ {
				switch args[i] {
				case "--a":
					i++
					p.DirA = args[i]
				case "--b":
					i++
					p.DirB = args[i]
				case "--out":
					i++
					p.Out = args[i]
				case "--ids":
					i++
					if args[i] != "" {
						p.IDs = strings.Split(args[i], ",")
					}
				}
			}
			res, code, err := execDiff(p)
			if err != nil {
				fmt.Fprintln(os.Stderr, err)
				os.Exit(code)
			}
			json.NewEncoder(os.Stdout).Encode(res)
			return
		case "filter":
			var p filterParams
			for i := 1; i < len(args); i++ {
				switch args[i] {
				case "--source":
					i++
					p.Source = args[i]
				case "--out":
					i++
					p.Out = args[i]
				case "--ids":
					i++
					if args[i] != "" {
						p.IDs = strings.Split(args[i], ",")
					}
				}
			}
			res, code, err := execFilter(p)
			if err != nil {
				fmt.Fprintln(os.Stderr, err)
				os.Exit(code)
			}
			json.NewEncoder(os.Stdout).Encode(res)
			return
		case "aggregate":
			var p aggParams
			for i := 1; i < len(args); i++ {
				switch args[i] {
				case "--a":
					i++
					p.DirA = args[i]
				case "--b":
					i++
					p.DirB = args[i]
				case "--db":
					i++
					p.DB = args[i]
				case "--out":
					i++
					p.Out = args[i]
				case "--expected":
					i++
					p.Expected, _ = strconv.Atoi(args[i])
				}
			}
			res, err := execAggregate(p)
			if err != nil {
				fmt.Fprintln(os.Stderr, err)
				os.Exit(1)
			}
			json.NewEncoder(os.Stdout).Encode(res)
			return
		}
	}
	binMode := false
	useSHA := false
	for _, a := range args {
		if a == "--bin" {
			binMode = true
		} else if a == "--sha256" {
			useSHA = true
		}
	}
	if err := runStream(binMode, useSHA); err != nil {
		os.Exit(1)
	}
}
