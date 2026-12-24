package main

import (
	"bufio"
	"bytes"
	"encoding/binary"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"sort"
	"strings"
)

const (
	idxMagic   = "FGIDX002"
	deltaMagic = "FGDLT002"
	nullChild  = uint32(0xffffffff)
)

type NodeRec struct {
	Pos          uint32
	EndPos       uint32
	Parent       uint32
	IDOff        uint32
	IDLen        uint32
	NameOff      uint32
	NameLen      uint32
	ChildOff     uint32
	ChildLen     uint32
	Start        int64
	PrefixEnd    int64
	SuffixStart  int64
	Stop         int64
	KindIdx      uint16
	SubtreeDepth uint16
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

// OffsetRec stores exact byte offsets for a node whose semantic hash matches
// the base checkpoint but whose byte spans changed (e.g. reformatted JSON).
type OffsetRec struct {
	Pos         uint32
	Start       int64
	PrefixEnd   int64
	SuffixStart int64
	Stop        int64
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
	Kinds        []string
	Nodes        []NodeRec // 0-indexed: Nodes[pos-1] has Pos == pos
	Hashes       []byte    // flat: Nodes[i] hash is Hashes[i*HashLen : (i+1)*HashLen]
	Strings      []byte
	Children     []byte
	HTMask       uint32
	HTPos        []uint32
}

func (b *BinaryIndex) ApproxBytes() int64 {
	return int64(len(b.Nodes))*72 +
		int64(len(b.Hashes)) +
		int64(len(b.Strings)) +
		int64(len(b.Children)) +
		int64(len(b.HTPos))*4 +
		int64(len(b.Kinds))*32 + 1024
}

func (b *BinaryIndex) IDStr(n *NodeRec) string   { return string(b.Strings[n.IDOff : n.IDOff+n.IDLen]) }
func (b *BinaryIndex) IDBytes(n *NodeRec) []byte { return b.Strings[n.IDOff : n.IDOff+n.IDLen] }
func (b *BinaryIndex) NameStr(n *NodeRec) string {
	return string(b.Strings[n.NameOff : n.NameOff+n.NameLen])
}
func (b *BinaryIndex) NameBytes(n *NodeRec) []byte {
	return b.Strings[n.NameOff : n.NameOff+n.NameLen]
}
func (b *BinaryIndex) KindStr(n *NodeRec) string {
	if int(n.KindIdx) < len(b.Kinds) {
		return b.Kinds[n.KindIdx]
	}
	return ""
}
func (b *BinaryIndex) HashAt(i int) []byte {
	off := i * b.HashLen
	return b.Hashes[off : off+b.HashLen]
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
	for i := range b.Nodes {
		id := b.IDBytes(&b.Nodes[i])
		h := hashBytesFast(id)
		slot := uint32(h) & b.HTMask
		for b.HTPos[slot] != 0 {
			slot = (slot + 1) & b.HTMask
		}
		b.HTPos[slot] = b.Nodes[i].Pos
	}
}

func (b *BinaryIndex) LookupIDBytes(id []byte) *NodeRec {
	if len(b.HTPos) == 0 {
		return nil
	}
	h := hashBytesFast(id)
	slot := uint32(h) & b.HTMask
	wantLen := uint32(len(id))
	for {
		pos := b.HTPos[slot]
		if pos == 0 {
			return nil
		}
		n := &b.Nodes[pos-1]
		if n.IDLen == wantLen && bytes.Equal(b.Strings[n.IDOff:n.IDOff+n.IDLen], id) {
			return n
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
	wantLen := uint32(len(id))
	for {
		pos := b.HTPos[slot]
		if pos == 0 {
			return nil
		}
		n := &b.Nodes[pos-1]
		if n.IDLen == wantLen && string(b.Strings[n.IDOff:n.IDOff+n.IDLen]) == id {
			return n
		}
		slot = (slot + 1) & b.HTMask
	}
}

func appendUvarint(dst []byte, v uint64) []byte {
	var tmp [binary.MaxVarintLen64]byte
	n := binary.PutUvarint(tmp[:], v)
	return append(dst, tmp[:n]...)
}

func appendVarint(dst []byte, v int64) []byte {
	var tmp [binary.MaxVarintLen64]byte
	n := binary.PutVarint(tmp[:], v)
	return append(dst, tmp[:n]...)
}

func readUvarintAt(data []byte, off *int) (uint64, error) {
	v, n := binary.Uvarint(data[*off:])
	if n <= 0 {
		return 0, errors.New("corrupt varint")
	}
	*off += n
	return v, nil
}

func readVarintAt(data []byte, off *int) (int64, error) {
	v, n := binary.Varint(data[*off:])
	if n <= 0 {
		return 0, errors.New("corrupt svarint")
	}
	*off += n
	return v, nil
}

func encodeKinds(dst []byte, kinds []string) []byte {
	dst = appendUvarint(dst, uint64(len(kinds)))
	for _, k := range kinds {
		dst = appendUvarint(dst, uint64(len(k)))
		dst = append(dst, k...)
	}
	return dst
}

func decodeKinds(data []byte, off *int) ([]string, error) {
	cnt, err := readUvarintAt(data, off)
	if err != nil || cnt > 65535 {
		return nil, errors.New("corrupt kinds count")
	}
	kinds := make([]string, int(cnt))
	for i := range kinds {
		ln, err := readUvarintAt(data, off)
		if err != nil || *off+int(ln) > len(data) {
			return nil, errors.New("truncated kinds table")
		}
		kinds[i] = string(data[*off : *off+int(ln)])
		*off += int(ln)
	}
	return kinds, nil
}

// encodeNodeRecs writes compact delta-varint encoded NodeRec metadata.
// When sequentialPos is true, n.Pos == i+1 is implicit and omitted.
func encodeNodeRecs(dst []byte, nodes []NodeRec, sequentialPos bool) []byte {
	var prevIDEnd uint32
	var prevChildEnd uint32
	var prevStart int64
	var prevPos uint32
	for i := range nodes {
		n := &nodes[i]
		var flags byte
		hasChildren := n.ChildLen != nullChild
		hasSuffix := n.SuffixStart != n.Stop || n.PrefixEnd != n.Stop
		isLeaf := n.EndPos == n.Pos && n.SubtreeDepth == 0
		idSeq := n.IDOff == prevIDEnd
		childSeq := hasChildren && n.ChildOff == prevChildEnd
		if hasChildren {
			flags |= 1 << 0
		}
		if hasSuffix {
			flags |= 1 << 1
		}
		if isLeaf {
			flags |= 1 << 2
		}
		if idSeq {
			flags |= 1 << 3
		}
		if childSeq {
			flags |= 1 << 4
		}
		dst = append(dst, flags)
		if !sequentialPos {
			dst = appendUvarint(dst, uint64(n.Pos-prevPos))
			prevPos = n.Pos
		}
		if !isLeaf {
			dst = appendUvarint(dst, uint64(n.EndPos-n.Pos))
			dst = appendUvarint(dst, uint64(n.SubtreeDepth))
		}
		dst = appendUvarint(dst, uint64(n.Pos-n.Parent))
		if !idSeq {
			dst = appendVarint(dst, int64(n.IDOff)-int64(prevIDEnd))
		}
		dst = appendUvarint(dst, uint64(n.IDLen))
		prevIDEnd = n.IDOff + n.IDLen
		dst = appendUvarint(dst, uint64(n.NameOff))
		dst = appendUvarint(dst, uint64(n.NameLen))
		dst = appendUvarint(dst, uint64(n.KindIdx))
		if hasChildren {
			if !childSeq {
				dst = appendVarint(dst, int64(n.ChildOff)-int64(prevChildEnd))
			}
			dst = appendUvarint(dst, uint64(n.ChildLen))
			prevChildEnd = n.ChildOff + n.ChildLen
		}
		dst = appendVarint(dst, n.Start-prevStart)
		prevStart = n.Start
		if hasSuffix {
			dst = appendUvarint(dst, uint64(n.PrefixEnd-n.Start))
			dst = appendUvarint(dst, uint64(n.SuffixStart-n.PrefixEnd))
			dst = appendUvarint(dst, uint64(n.Stop-n.SuffixStart))
		} else {
			dst = appendUvarint(dst, uint64(n.Stop-n.Start))
		}
	}
	return dst
}

func decodeNodeRecs(data []byte, off *int, count int, sequentialPos bool) ([]NodeRec, error) {
	nodes := make([]NodeRec, count)
	var prevIDEnd uint32
	var prevChildEnd uint32
	var prevStart int64
	var prevPos uint32
	for i := 0; i < count; i++ {
		if *off >= len(data) {
			return nil, errors.New("truncated node records")
		}
		flags := data[*off]
		*off++
		hasChildren := flags&(1<<0) != 0
		hasSuffix := flags&(1<<1) != 0
		isLeaf := flags&(1<<2) != 0
		idSeq := flags&(1<<3) != 0
		childSeq := flags&(1<<4) != 0

		n := &nodes[i]
		if sequentialPos {
			n.Pos = uint32(i + 1)
		} else {
			dp, err := readUvarintAt(data, off)
			if err != nil {
				return nil, err
			}
			n.Pos = prevPos + uint32(dp)
			prevPos = n.Pos
		}
		if isLeaf {
			n.EndPos = n.Pos
			n.SubtreeDepth = 0
		} else {
			de, err := readUvarintAt(data, off)
			if err != nil {
				return nil, err
			}
			sd, err := readUvarintAt(data, off)
			if err != nil {
				return nil, err
			}
			n.EndPos = n.Pos + uint32(de)
			n.SubtreeDepth = uint16(sd)
		}
		dp, err := readUvarintAt(data, off)
		if err != nil {
			return nil, err
		}
		n.Parent = n.Pos - uint32(dp)

		if idSeq {
			n.IDOff = prevIDEnd
		} else {
			di, err := readVarintAt(data, off)
			if err != nil {
				return nil, err
			}
			n.IDOff = uint32(int64(prevIDEnd) + di)
		}
		il, err := readUvarintAt(data, off)
		if err != nil {
			return nil, err
		}
		n.IDLen = uint32(il)
		prevIDEnd = n.IDOff + n.IDLen

		no, err := readUvarintAt(data, off)
		if err != nil {
			return nil, err
		}
		nl, err := readUvarintAt(data, off)
		if err != nil {
			return nil, err
		}
		n.NameOff = uint32(no)
		n.NameLen = uint32(nl)

		ki, err := readUvarintAt(data, off)
		if err != nil {
			return nil, err
		}
		n.KindIdx = uint16(ki)

		if hasChildren {
			if childSeq {
				n.ChildOff = prevChildEnd
			} else {
				dc, err := readVarintAt(data, off)
				if err != nil {
					return nil, err
				}
				n.ChildOff = uint32(int64(prevChildEnd) + dc)
			}
			cl, err := readUvarintAt(data, off)
			if err != nil {
				return nil, err
			}
			n.ChildLen = uint32(cl)
			prevChildEnd = n.ChildOff + n.ChildLen
		} else {
			n.ChildLen = nullChild
		}

		ds, err := readVarintAt(data, off)
		if err != nil {
			return nil, err
		}
		n.Start = prevStart + ds
		prevStart = n.Start
		if hasSuffix {
			pLen, err := readUvarintAt(data, off)
			if err != nil {
				return nil, err
			}
			gLen, err := readUvarintAt(data, off)
			if err != nil {
				return nil, err
			}
			sLen, err := readUvarintAt(data, off)
			if err != nil {
				return nil, err
			}
			n.PrefixEnd = n.Start + int64(pLen)
			n.SuffixStart = n.PrefixEnd + int64(gLen)
			n.Stop = n.SuffixStart + int64(sLen)
		} else {
			sz, err := readUvarintAt(data, off)
			if err != nil {
				return nil, err
			}
			n.Stop = n.Start + int64(sz)
			n.PrefixEnd = n.Stop
			n.SuffixStart = n.Stop
		}
	}
	return nodes, nil
}

func (b *BinaryIndex) WriteFile(path string) error {
	f, err := os.Create(path)
	if err != nil {
		return err
	}
	defer f.Close()
	bw := bufio.NewWriterSize(f, 256<<10)

	kindsBuf := encodeKinds(nil, b.Kinds)
	nodesBuf := make([]byte, 0, len(b.Nodes)*16+64)
	nodesBuf = encodeNodeRecs(nodesBuf, b.Nodes, true)

	var hdr [64]byte
	copy(hdr[0:8], idxMagic)
	binary.LittleEndian.PutUint32(hdr[8:12], uint32(b.HashLen))
	binary.LittleEndian.PutUint32(hdr[12:16], uint32(len(b.Nodes)))
	binary.LittleEndian.PutUint32(hdr[16:20], uint32(len(kindsBuf)))
	binary.LittleEndian.PutUint32(hdr[20:24], uint32(len(nodesBuf)))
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
	if _, err := bw.Write(kindsBuf); err != nil {
		return err
	}
	if _, err := bw.Write(nodesBuf); err != nil {
		return err
	}
	if _, err := bw.Write(b.Hashes); err != nil {
		return err
	}
	if _, err := bw.Write(b.Strings); err != nil {
		return err
	}
	if _, err := bw.Write(b.Children); err != nil {
		return err
	}
	return bw.Flush()
}

func ReadBinaryIndex(path string) (*BinaryIndex, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	if len(data) < 64 || string(data[0:8]) != idxMagic {
		return nil, errors.New("invalid or unsupported index.idx")
	}
	b := &BinaryIndex{HashLen: int(binary.LittleEndian.Uint32(data[8:12]))}
	nCount := int(binary.LittleEndian.Uint32(data[12:16]))
	kindsLen := int(binary.LittleEndian.Uint32(data[16:20]))
	nodesLen := int(binary.LittleEndian.Uint32(data[20:24]))
	strLen := int(binary.LittleEndian.Uint64(data[24:32]))
	childLen := int(binary.LittleEndian.Uint64(data[32:40]))
	verLen := int(binary.LittleEndian.Uint32(data[40:44]))
	lmLen := int(binary.LittleEndian.Uint32(data[44:48]))

	off := 64
	hashBytes := nCount * b.HashLen
	if off+verLen+lmLen+kindsLen+nodesLen+hashBytes+strLen+childLen > len(data) {
		return nil, errors.New("truncated index.idx")
	}
	b.Version = string(data[off : off+verLen])
	off += verLen
	b.LastModified = string(data[off : off+lmLen])
	off += lmLen

	kOff := off
	b.Kinds, err = decodeKinds(data[:off+kindsLen], &kOff)
	if err != nil {
		return nil, err
	}
	off += kindsLen

	nOff := off
	b.Nodes, err = decodeNodeRecs(data[:off+nodesLen], &nOff, nCount, true)
	if err != nil {
		return nil, err
	}
	off += nodesLen

	b.Hashes = make([]byte, hashBytes)
	copy(b.Hashes, data[off:off+hashBytes])
	off += hashBytes
	b.Strings = make([]byte, strLen)
	copy(b.Strings, data[off:off+strLen])
	off += strLen
	b.Children = make([]byte, childLen)
	copy(b.Children, data[off:off+childLen])
	b.BuildHT()
	return b, nil
}

type DeltaIndex struct {
	Mode            uint32 // 1 = sparse, 2 = structural
	HashLen         int
	NodeCount       uint32
	Kinds           []string
	Overrides       []NodeRec
	OvHashes        []byte
	Strings         []byte
	Children        []byte
	Shifts          []ShiftRec
	Spans           []SpanRec
	Offsets         []OffsetRec // sorted by Pos
	ChangesFromBase []ChangeBaseRec
	byPos           map[uint32]int
	byID            map[string]int
	spansByBas      []int
}

func (d *DeltaIndex) ApproxBytes() int64 {
	return int64(len(d.Overrides))*72 +
		int64(len(d.OvHashes)) +
		int64(len(d.Strings)) +
		int64(len(d.Children)) +
		int64(len(d.Shifts))*16 +
		int64(len(d.Spans))*32 +
		int64(len(d.Offsets))*40 +
		int64(len(d.ChangesFromBase))*40 +
		int64(len(d.byPos))*32 +
		int64(len(d.byID))*48 + 1024
}

func (d *DeltaIndex) KindStr(n *NodeRec) string {
	if int(n.KindIdx) < len(d.Kinds) {
		return d.Kinds[n.KindIdx]
	}
	return ""
}

func (d *DeltaIndex) HashAt(i int) []byte {
	off := i * d.HashLen
	return d.OvHashes[off : off+d.HashLen]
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

func encodeOffsets(dst []byte, offs []OffsetRec) []byte {
	var prevPos uint32
	var prevStart int64
	for i := range offs {
		o := &offs[i]
		hasSuffix := o.SuffixStart != o.Stop || o.PrefixEnd != o.Stop
		dp := uint64(o.Pos - prevPos)
		prevPos = o.Pos
		tag := dp << 1
		if hasSuffix {
			tag |= 1
		}
		dst = appendUvarint(dst, tag)
		dst = appendVarint(dst, o.Start-prevStart)
		prevStart = o.Start
		if hasSuffix {
			dst = appendUvarint(dst, uint64(o.PrefixEnd-o.Start))
			dst = appendUvarint(dst, uint64(o.SuffixStart-o.PrefixEnd))
			dst = appendUvarint(dst, uint64(o.Stop-o.SuffixStart))
		} else {
			dst = appendUvarint(dst, uint64(o.Stop-o.Start))
		}
	}
	return dst
}

func decodeOffsets(data []byte, off *int, count int) ([]OffsetRec, error) {
	if count == 0 {
		return nil, nil
	}
	offs := make([]OffsetRec, count)
	var prevPos uint32
	var prevStart int64
	for i := 0; i < count; i++ {
		tag, err := readUvarintAt(data, off)
		if err != nil {
			return nil, err
		}
		hasSuffix := (tag & 1) != 0
		pos := prevPos + uint32(tag>>1)
		prevPos = pos
		ds, err := readVarintAt(data, off)
		if err != nil {
			return nil, err
		}
		start := prevStart + ds
		prevStart = start
		o := &offs[i]
		o.Pos = pos
		o.Start = start
		if hasSuffix {
			pLen, err := readUvarintAt(data, off)
			if err != nil {
				return nil, err
			}
			gLen, err := readUvarintAt(data, off)
			if err != nil {
				return nil, err
			}
			sLen, err := readUvarintAt(data, off)
			if err != nil {
				return nil, err
			}
			o.PrefixEnd = start + int64(pLen)
			o.SuffixStart = o.PrefixEnd + int64(gLen)
			o.Stop = o.SuffixStart + int64(sLen)
		} else {
			sz, err := readUvarintAt(data, off)
			if err != nil {
				return nil, err
			}
			o.Stop = start + int64(sz)
			o.PrefixEnd = o.Stop
			o.SuffixStart = o.Stop
		}
	}
	return offs, nil
}

func (d *DeltaIndex) WriteFile(path string) error {
	f, err := os.Create(path)
	if err != nil {
		return err
	}
	defer f.Close()
	bw := bufio.NewWriterSize(f, 64<<10)

	kindsBuf := encodeKinds(nil, d.Kinds)
	ovBuf := make([]byte, 0, len(d.Overrides)*20+16)
	ovBuf = encodeNodeRecs(ovBuf, d.Overrides, false)
	offBuf := make([]byte, 0, len(d.Offsets)*8+16)
	offBuf = encodeOffsets(offBuf, d.Offsets)

	var body []byte
	var prevShPos uint32
	var prevShDelta int64
	for _, s := range d.Shifts {
		body = appendUvarint(body, uint64(s.Pos-prevShPos))
		body = appendVarint(body, s.Delta-prevShDelta)
		prevShPos = s.Pos
		prevShDelta = s.Delta
	}
	for _, s := range d.Spans {
		body = appendUvarint(body, uint64(s.Pos))
		body = appendUvarint(body, uint64(s.EndPos-s.Pos))
		body = appendUvarint(body, uint64(s.BasePos))
		body = appendUvarint(body, uint64(s.BaseEnd-s.BasePos))
		body = appendVarint(body, s.Shift)
		body = appendUvarint(body, uint64(s.RootParent))
	}
	for _, c := range d.ChangesFromBase {
		flags := uint64(len(c.ID)) << 1
		if c.Moved {
			flags |= 1
		}
		body = appendUvarint(body, flags)
		body = appendUvarint(body, uint64(c.Pos))
		body = appendUvarint(body, uint64(c.BasePos))
		body = append(body, c.ID...)
	}

	var hdr [80]byte
	copy(hdr[0:8], deltaMagic)
	binary.LittleEndian.PutUint32(hdr[8:12], d.Mode)
	binary.LittleEndian.PutUint32(hdr[12:16], uint32(d.HashLen))
	binary.LittleEndian.PutUint32(hdr[16:20], d.NodeCount)
	binary.LittleEndian.PutUint32(hdr[20:24], uint32(len(d.Overrides)))
	binary.LittleEndian.PutUint32(hdr[24:28], uint32(len(d.Shifts)))
	binary.LittleEndian.PutUint32(hdr[28:32], uint32(len(d.Spans)))
	binary.LittleEndian.PutUint32(hdr[32:36], uint32(len(d.ChangesFromBase)))
	binary.LittleEndian.PutUint32(hdr[36:40], uint32(len(d.Offsets)))
	binary.LittleEndian.PutUint32(hdr[40:44], uint32(len(kindsBuf)))
	binary.LittleEndian.PutUint32(hdr[44:48], uint32(len(ovBuf)))
	binary.LittleEndian.PutUint32(hdr[48:52], uint32(len(offBuf)))
	binary.LittleEndian.PutUint32(hdr[52:56], uint32(len(body)))
	binary.LittleEndian.PutUint64(hdr[56:64], uint64(len(d.Strings)))
	binary.LittleEndian.PutUint64(hdr[64:72], uint64(len(d.Children)))
	if _, err := bw.Write(hdr[:]); err != nil {
		return err
	}
	if _, err := bw.Write(kindsBuf); err != nil {
		return err
	}
	if _, err := bw.Write(ovBuf); err != nil {
		return err
	}
	if _, err := bw.Write(d.OvHashes); err != nil {
		return err
	}
	if _, err := bw.Write(d.Strings); err != nil {
		return err
	}
	if _, err := bw.Write(d.Children); err != nil {
		return err
	}
	if _, err := bw.Write(offBuf); err != nil {
		return err
	}
	if _, err := bw.Write(body); err != nil {
		return err
	}
	return bw.Flush()
}

func ReadDeltaIndex(path string) (*DeltaIndex, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	if len(data) < 80 || string(data[0:8]) != deltaMagic {
		return nil, errors.New("invalid or unsupported delta.idx")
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
	nOff := int(binary.LittleEndian.Uint32(data[36:40]))
	kindsLen := int(binary.LittleEndian.Uint32(data[40:44]))
	ovLen := int(binary.LittleEndian.Uint32(data[44:48]))
	offLen := int(binary.LittleEndian.Uint32(data[48:52]))
	bodyLen := int(binary.LittleEndian.Uint32(data[52:56]))
	strLen := int(binary.LittleEndian.Uint64(data[56:64]))
	childLen := int(binary.LittleEndian.Uint64(data[64:72]))

	off := 80
	hashBytes := nOv * d.HashLen
	if off+kindsLen+ovLen+hashBytes+strLen+childLen+offLen+bodyLen > len(data) {
		return nil, errors.New("truncated delta.idx")
	}
	kOff := off
	d.Kinds, err = decodeKinds(data[:off+kindsLen], &kOff)
	if err != nil {
		return nil, err
	}
	off += kindsLen

	nOffPos := off
	d.Overrides, err = decodeNodeRecs(data[:off+ovLen], &nOffPos, nOv, false)
	if err != nil {
		return nil, err
	}
	off += ovLen

	d.OvHashes = make([]byte, hashBytes)
	copy(d.OvHashes, data[off:off+hashBytes])
	off += hashBytes
	d.Strings = make([]byte, strLen)
	copy(d.Strings, data[off:off+strLen])
	off += strLen
	d.Children = make([]byte, childLen)
	copy(d.Children, data[off:off+childLen])
	off += childLen

	oOff := off
	d.Offsets, err = decodeOffsets(data[:off+offLen], &oOff, nOff)
	if err != nil {
		return nil, err
	}
	off += offLen

	bOff := off
	bodyEnd := off + bodyLen
	d.Shifts = make([]ShiftRec, nSh)
	var prevShPos uint32
	var prevShDelta int64
	for i := 0; i < nSh; i++ {
		dp, err := readUvarintAt(data[:bodyEnd], &bOff)
		if err != nil {
			return nil, err
		}
		dd, err := readVarintAt(data[:bodyEnd], &bOff)
		if err != nil {
			return nil, err
		}
		prevShPos += uint32(dp)
		prevShDelta += dd
		d.Shifts[i] = ShiftRec{Pos: prevShPos, Delta: prevShDelta}
	}
	d.Spans = make([]SpanRec, nSp)
	for i := 0; i < nSp; i++ {
		pos, err := readUvarintAt(data[:bodyEnd], &bOff)
		if err != nil {
			return nil, err
		}
		spanLen, err := readUvarintAt(data[:bodyEnd], &bOff)
		if err != nil {
			return nil, err
		}
		bpos, err := readUvarintAt(data[:bodyEnd], &bOff)
		if err != nil {
			return nil, err
		}
		bLen, err := readUvarintAt(data[:bodyEnd], &bOff)
		if err != nil {
			return nil, err
		}
		sh, err := readVarintAt(data[:bodyEnd], &bOff)
		if err != nil {
			return nil, err
		}
		rp, err := readUvarintAt(data[:bodyEnd], &bOff)
		if err != nil {
			return nil, err
		}
		d.Spans[i] = SpanRec{
			Pos:        uint32(pos),
			EndPos:     uint32(pos + spanLen),
			BasePos:    uint32(bpos),
			BaseEnd:    uint32(bpos + bLen),
			Shift:      sh,
			RootParent: uint32(rp),
		}
	}
	d.ChangesFromBase = make([]ChangeBaseRec, nCh)
	for i := 0; i < nCh; i++ {
		flags, err := readUvarintAt(data[:bodyEnd], &bOff)
		if err != nil {
			return nil, err
		}
		pos, err := readUvarintAt(data[:bodyEnd], &bOff)
		if err != nil {
			return nil, err
		}
		bpos, err := readUvarintAt(data[:bodyEnd], &bOff)
		if err != nil {
			return nil, err
		}
		idLen := int(flags >> 1)
		if bOff+idLen > bodyEnd {
			return nil, errors.New("truncated changes in delta.idx")
		}
		d.ChangesFromBase[i] = ChangeBaseRec{
			ID:      string(data[bOff : bOff+idLen]),
			Pos:     uint32(pos),
			BasePos: uint32(bpos),
			Moved:   (flags & 1) != 0,
		}
		bOff += idLen
	}
	d.InitLookups()
	return d, nil
}

// ============================================================================
// VersionView: unified O(1)/O(log K) access over full or delta binary indexes
// ============================================================================

type ResolvedNode struct {
	Pos          uint32
	EndPos       uint32
	Parent       uint32
	ID           []byte
	Name         []byte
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

type indexGenInfo struct {
	Format   int    `json:"format"`
	Dir      string `json:"dir"`
	HasDelta bool   `json:"hasDelta"`
}

type genPtrState uint8

const (
	genPtrMissing genPtrState = iota
	genPtrValid
	genPtrCorrupt
	genPtrUnreadable
)

const mirrorStateFile = ".mirror.active"

func readIndexGen(dir string) (indexGenInfo, genPtrState, error) {
	raw, err := os.ReadFile(filepath.Join(dir, "index.gen"))
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return indexGenInfo{}, genPtrMissing, nil
		}
		return indexGenInfo{}, genPtrUnreadable, err
	}
	var info indexGenInfo
	if err := json.Unmarshal(raw, &info); err != nil {
		return indexGenInfo{}, genPtrCorrupt, nil
	}
	if info.Format != 2 || !strings.HasPrefix(info.Dir, ".idxgen.") || strings.ContainsAny(info.Dir, `/\`) || strings.Contains(info.Dir, "..") {
		return indexGenInfo{}, genPtrCorrupt, nil
	}
	return info, genPtrValid, nil
}

func checkMirrorAbsent(dir string) error {
	_, err := os.Stat(filepath.Join(dir, mirrorStateFile))
	if err == nil {
		return errors.New("incomplete top-level index mirror")
	}
	if !errors.Is(err, os.ErrNotExist) {
		return err
	}
	return nil
}

func validateTopLevelFallback(dir string) (bool, error) {
	if err := checkMirrorAbsent(dir); err != nil {
		return false, err
	}
	_, idxErr := os.Stat(filepath.Join(dir, "index.idx"))
	if idxErr != nil {
		return false, idxErr
	}
	_, dltDBErr := os.Stat(filepath.Join(dir, "delta.db"))
	if dltDBErr != nil && !errors.Is(dltDBErr, os.ErrNotExist) {
		return false, dltDBErr
	}
	hasDltDB := dltDBErr == nil
	_, dltIdxErr := os.Stat(filepath.Join(dir, "delta.idx"))
	if dltIdxErr != nil && !errors.Is(dltIdxErr, os.ErrNotExist) {
		return false, dltIdxErr
	}
	hasDltIdx := dltIdxErr == nil
	if hasDltDB != hasDltIdx {
		return false, errors.New("mixed top-level delta index state")
	}
	return hasDltIdx, nil
}

func resolveIndexDir(dir string) (string, string, bool, error) {
	info, st, err := readIndexGen(dir)
	switch st {
	case genPtrUnreadable:
		return "", "", false, err
	case genPtrValid:
		cand := filepath.Join(dir, info.Dir)
		_, idxErr := os.Stat(filepath.Join(cand, "index.idx"))
		if idxErr == nil {
			if !info.HasDelta {
				_, dltErr := os.Stat(filepath.Join(cand, "delta.db"))
				if errors.Is(dltErr, os.ErrNotExist) {
					return cand, info.Dir, false, nil
				}
				if dltErr != nil {
					return "", "", false, dltErr
				}
			} else {
				_, dltErr := os.Stat(filepath.Join(cand, "delta.idx"))
				if dltErr == nil {
					return cand, info.Dir, true, nil
				}
				if !errors.Is(dltErr, os.ErrNotExist) {
					return "", "", false, dltErr
				}
			}
		} else if !errors.Is(idxErr, os.ErrNotExist) {
			return "", "", false, idxErr
		}
		// Target generation confirmed incomplete/missing; only fall back if top-level is provably consistent.
		hasDlt, fbErr := validateTopLevelFallback(dir)
		if fbErr != nil {
			return "", "", false, fbErr
		}
		return dir, "", hasDlt, nil
	case genPtrCorrupt:
		hasDlt, fbErr := validateTopLevelFallback(dir)
		if fbErr != nil {
			return "", "", false, fbErr
		}
		return dir, "", hasDlt, nil
	default: // genPtrMissing
		if err := checkMirrorAbsent(dir); err != nil {
			return "", "", false, err
		}
		_, dltDBErr := os.Stat(filepath.Join(dir, "delta.db"))
		if dltDBErr != nil && !errors.Is(dltDBErr, os.ErrNotExist) {
			return "", "", false, dltDBErr
		}
		hasDltDB := dltDBErr == nil
		_, dltIdxErr := os.Stat(filepath.Join(dir, "delta.idx"))
		if dltIdxErr != nil && !errors.Is(dltIdxErr, os.ErrNotExist) {
			return "", "", false, dltIdxErr
		}
		hasDltIdx := dltIdxErr == nil
		if hasDltDB != hasDltIdx {
			return "", "", false, errors.New("mixed top-level delta index state")
		}
		return dir, "", hasDltIdx, nil
	}
}

func OpenVersionViewCached(dir string) (*VersionView, error) {
	var lastErr error
	for attempt := 0; attempt < 3; attempt++ {
		idxDir, genBefore, hasDelta, err := resolveIndexDir(dir)
		if err != nil {
			return nil, err
		}
		base, err := globalCache.GetBase(filepath.Join(idxDir, "index.idx"))
		if err != nil {
			lastErr = err
			_, genNow, _, rerr := resolveIndexDir(dir)
			if rerr == nil && genNow != genBefore {
				continue
			}
			return nil, err
		}
		var delta *DeltaIndex
		if hasDelta {
			delta, err = globalCache.GetDelta(filepath.Join(idxDir, "delta.idx"))
			if err != nil {
				lastErr = err
				_, genNow, _, rerr := resolveIndexDir(dir)
				if rerr == nil && genNow != genBefore {
					continue
				}
				return nil, err
			}
		}
		_, genAfter, _, err := resolveIndexDir(dir)
		if err != nil {
			return nil, err
		}
		if genAfter == genBefore {
			return &VersionView{Base: base, Delta: delta}, nil
		}
	}
	if lastErr != nil {
		return nil, lastErr
	}
	return nil, errors.New("index generation changed concurrently")
}

func OpenVersionPairCached(dirA, dirB string) (*VersionView, *VersionView, bool, error) {
	var lastErr error
	for attempt := 0; attempt < 3; attempt++ {
		idxA, genA, hasDeltaA, err := resolveIndexDir(dirA)
		if err != nil {
			return nil, nil, false, err
		}
		idxB, genB, hasDeltaB, err := resolveIndexDir(dirB)
		if err != nil {
			return nil, nil, false, err
		}
		pathIdxA := filepath.Join(idxA, "index.idx")
		pathIdxB := filepath.Join(idxB, "index.idx")
		shared := sameFile(pathIdxA, pathIdxB)

		baseA, err := globalCache.GetBase(pathIdxA)
		if err != nil {
			lastErr = err
			if _, gA2, _, rerr := resolveIndexDir(dirA); rerr == nil && gA2 != genA {
				continue
			}
			return nil, nil, false, err
		}
		var baseB *BinaryIndex
		if shared {
			baseB = baseA
		} else {
			baseB, err = globalCache.GetBase(pathIdxB)
			if err != nil {
				lastErr = err
				if _, gB2, _, rerr := resolveIndexDir(dirB); rerr == nil && gB2 != genB {
					continue
				}
				return nil, nil, false, err
			}
		}
		var deltaA, deltaB *DeltaIndex
		if hasDeltaA {
			deltaA, err = globalCache.GetDelta(filepath.Join(idxA, "delta.idx"))
			if err != nil {
				lastErr = err
				if _, gA2, _, rerr := resolveIndexDir(dirA); rerr == nil && gA2 != genA {
					continue
				}
				return nil, nil, false, err
			}
		}
		if hasDeltaB {
			deltaB, err = globalCache.GetDelta(filepath.Join(idxB, "delta.idx"))
			if err != nil {
				lastErr = err
				if _, gB2, _, rerr := resolveIndexDir(dirB); rerr == nil && gB2 != genB {
					continue
				}
				return nil, nil, false, err
			}
		}
		_, genA2, _, err := resolveIndexDir(dirA)
		if err != nil {
			return nil, nil, false, err
		}
		_, genB2, _, err := resolveIndexDir(dirB)
		if err != nil {
			return nil, nil, false, err
		}
		if genA2 == genA && genB2 == genB {
			return &VersionView{Base: baseA, Delta: deltaA}, &VersionView{Base: baseB, Delta: deltaB}, shared, nil
		}
	}
	if lastErr != nil {
		return nil, nil, false, lastErr
	}
	return nil, nil, false, errors.New("index generation changed concurrently")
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

func (v *VersionView) lookupOffset(pos uint32) (OffsetRec, bool) {
	offs := v.Delta.Offsets
	if len(offs) == 0 {
		return OffsetRec{}, false
	}
	i := sort.Search(len(offs), func(i int) bool { return offs[i].Pos >= pos })
	if i < len(offs) && offs[i].Pos == pos {
		return offs[i], true
	}
	return OffsetRec{}, false
}

func (v *VersionView) resolveFromBase(baseIdx int, pos, endpos, parent uint32, disp int64) ResolvedNode {
	n := &v.Base.Nodes[baseIdx]
	rn := ResolvedNode{
		Pos:          pos,
		EndPos:       endpos,
		Parent:       parent,
		ID:           v.Base.IDBytes(n),
		Name:         v.Base.NameBytes(n),
		Kind:         v.Base.KindStr(n),
		Hash:         v.Base.HashAt(baseIdx),
		Start:        n.Start,
		PrefixEnd:    n.PrefixEnd,
		SuffixStart:  n.SuffixStart,
		Stop:         n.Stop,
		Displacement: disp,
		Children:     v.Base.ChildBytes(n),
	}
	if v.Delta != nil && len(v.Delta.Offsets) > 0 {
		if off, ok := v.lookupOffset(pos); ok {
			rn.Start = off.Start
			rn.PrefixEnd = off.PrefixEnd
			rn.SuffixStart = off.SuffixStart
			rn.Stop = off.Stop
			rn.Displacement = 0
		}
	}
	return rn
}

func (v *VersionView) resolveFromOverride(ovIdx int) ResolvedNode {
	n := &v.Delta.Overrides[ovIdx]
	var ch []byte
	if n.ChildLen != nullChild {
		ch = v.Delta.Children[n.ChildOff : n.ChildOff+n.ChildLen]
	}
	return ResolvedNode{
		Pos:          n.Pos,
		EndPos:       n.EndPos,
		Parent:       n.Parent,
		ID:           v.Delta.Strings[n.IDOff : n.IDOff+n.IDLen],
		Name:         v.Delta.Strings[n.NameOff : n.NameOff+n.NameLen],
		Kind:         v.Delta.KindStr(n),
		Hash:         v.Delta.HashAt(ovIdx),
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
		return v.resolveFromBase(int(pos-1), n.Pos, n.EndPos, n.Parent, 0), true
	}
	if idx, ok := v.Delta.byPos[pos]; ok {
		return v.resolveFromOverride(idx), true
	}
	if v.Delta.Mode == 1 {
		if int(pos) > len(v.Base.Nodes) {
			return ResolvedNode{}, false
		}
		n := &v.Base.Nodes[pos-1]
		return v.resolveFromBase(int(pos-1), n.Pos, n.EndPos, n.Parent, v.shiftForSparse(pos)), true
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
	return v.resolveFromBase(int(bpos-1), pos, uint32(int64(n.EndPos)+deltaPos), parent, s.Shift), true
}

func (v *VersionView) ByIDBytes(id []byte) (ResolvedNode, bool) {
	if v.Delta == nil {
		n := v.Base.LookupIDBytes(id)
		if n == nil {
			return ResolvedNode{}, false
		}
		return v.resolveFromBase(int(n.Pos-1), n.Pos, n.EndPos, n.Parent, 0), true
	}
	if idx, ok := v.Delta.byID[string(id)]; ok {
		return v.resolveFromOverride(idx), true
	}
	n := v.Base.LookupIDBytes(id)
	if n == nil {
		return ResolvedNode{}, false
	}
	if v.Delta.Mode == 1 {
		return v.resolveFromBase(int(n.Pos-1), n.Pos, n.EndPos, n.Parent, v.shiftForSparse(n.Pos)), true
	}
	sb := v.Delta.spansByBas
	sp := v.Delta.Spans
	i := sort.Search(len(sb), func(i int) bool { return sp[sb[i]].BasePos > n.Pos }) - 1
	if i < 0 || n.Pos > sp[sb[i]].BaseEnd {
		return ResolvedNode{}, false
	}
	s := &sp[sb[i]]
	deltaPos := int64(s.Pos) - int64(s.BasePos)
	pos := uint32(int64(n.Pos) + deltaPos)
	var parent uint32
	if n.Pos == s.BasePos {
		parent = s.RootParent
	} else {
		parent = uint32(int64(n.Parent) + deltaPos)
	}
	return v.resolveFromBase(int(n.Pos-1), pos, uint32(int64(n.EndPos)+deltaPos), parent, s.Shift), true
}

func (v *VersionView) ByID(id string) (ResolvedNode, bool) {
	if v.Delta == nil {
		n := v.Base.LookupID(id)
		if n == nil {
			return ResolvedNode{}, false
		}
		return v.resolveFromBase(int(n.Pos-1), n.Pos, n.EndPos, n.Parent, 0), true
	}
	if idx, ok := v.Delta.byID[id]; ok {
		return v.resolveFromOverride(idx), true
	}
	n := v.Base.LookupID(id)
	if n == nil {
		return ResolvedNode{}, false
	}
	if v.Delta.Mode == 1 {
		return v.resolveFromBase(int(n.Pos-1), n.Pos, n.EndPos, n.Parent, v.shiftForSparse(n.Pos)), true
	}
	sb := v.Delta.spansByBas
	sp := v.Delta.Spans
	i := sort.Search(len(sb), func(i int) bool { return sp[sb[i]].BasePos > n.Pos }) - 1
	if i < 0 || n.Pos > sp[sb[i]].BaseEnd {
		return ResolvedNode{}, false
	}
	s := &sp[sb[i]]
	deltaPos := int64(s.Pos) - int64(s.BasePos)
	pos := uint32(int64(n.Pos) + deltaPos)
	var parent uint32
	if n.Pos == s.BasePos {
		parent = s.RootParent
	} else {
		parent = uint32(int64(n.Parent) + deltaPos)
	}
	return v.resolveFromBase(int(n.Pos-1), pos, uint32(int64(n.EndPos)+deltaPos), parent, s.Shift), true
}

func (v *VersionView) ParentIDBytes(parentPos uint32) ([]byte, bool) {
	if parentPos == 0 {
		return nil, false
	}
	if v.Delta == nil {
		if int(parentPos) > len(v.Base.Nodes) {
			return nil, false
		}
		return v.Base.IDBytes(&v.Base.Nodes[parentPos-1]), true
	}
	p, ok := v.ByPos(parentPos)
	if !ok {
		return nil, false
	}
	return p.ID, true
}

func (v *VersionView) ParentID(parentPos uint32) (string, bool) {
	id, ok := v.ParentIDBytes(parentPos)
	if !ok {
		return "", false
	}
	return string(id), true
}
