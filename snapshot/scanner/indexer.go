package main

import (
	"bufio"
	"bytes"
	"encoding/binary"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"sort"
	"strconv"
	"sync"
)

type pageInfo struct {
	ID    string `json:"id"`
	Name  string `json:"name"`
	Nodes uint32 `json:"nodes"`
}

type deferredParentCheck struct {
	parentPos      uint32
	childID        string
	childPos       uint32
	basePos        uint32
	baseParentID   string
	alreadyChanged bool
}

type strLoc struct {
	off uint32
	ln  uint32
}

type docScanner struct {
	js            *jsonStream
	useSHA        bool
	hashLen       int
	count         uint32
	hashers       []nodeHasher
	nodeDups      []dupSet
	valDups       []dupSet
	childJSONBufs [][]byte
	idBufs        [][]byte
	nameBufs      [][]byte
	kindBufs      [][]byte
	baseMmap      []byte
	keyBuf        []byte
	valBuf        []byte
	hashBuf       [32]byte
	pages         []pageInfo

	mode     int // 0=jsonl, 1=bin, 2=full, 3=delta
	bw       *bufio.Writer
	outBuf   []byte
	kindMap  map[string]uint16
	namePool map[string]strLoc

	fullIdx  *BinaryIndex
	parPages bool

	baseIdx         *BinaryIndex
	baseFile        *os.File
	cmpBufA         []byte
	cmpBufB         []byte
	expectedPos     uint32
	structural      bool
	overrides       []NodeRec
	ovHashes        []byte
	ovStrings       []byte
	ovChildren      []byte
	ovKinds         []string
	ovKindMap       map[string]uint16
	ovNamePool      map[string]strLoc
	spans           []SpanRec
	shiftsArr       []int64
	offsets         []OffsetRec
	baseSeen        []bool
	changesBase     []ChangeBaseRec
	deferredParents []deferredParentCheck
	overridesCt     uint32
	maxOvLimit      uint32
	skipFails       uint32
	formatOffsetCt  uint32
}

const missingShift int64 = -1 << 63

var errNewBase = errors.New("new base required")

func (s *docScanner) initStacks() {
	if len(s.hashers) == 0 {
		s.hashers = make([]nodeHasher, 8)
		for i := range s.hashers {
			s.hashers[i].Init(s.useSHA)
		}
		s.nodeDups = make([]dupSet, 8)
		s.valDups = make([]dupSet, 16)
		s.childJSONBufs = make([][]byte, 8)
		s.idBufs = make([][]byte, 8)
		s.nameBufs = make([][]byte, 8)
		s.kindBufs = make([][]byte, 8)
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

func (s *docScanner) ensureDepthBufs(depth int) {
	if depth >= len(s.childJSONBufs) {
		n := depth + 16
		grow := func(cur [][]byte) [][]byte {
			nb := make([][]byte, n)
			copy(nb, cur)
			return nb
		}
		s.childJSONBufs = grow(s.childJSONBufs)
		s.idBufs = grow(s.idBufs)
		s.nameBufs = grow(s.nameBufs)
		s.kindBufs = grow(s.kindBufs)
	}
}

func internKindIdx(kinds *[]string, km map[string]uint16, k string) uint16 {
	if idx, ok := km[k]; ok {
		return idx
	}
	idx := uint16(len(*kinds))
	*kinds = append(*kinds, k)
	km[k] = idx
	return idx
}

func internKindIdxBytes(kinds *[]string, km map[string]uint16, k []byte) uint16 {
	if idx, ok := km[string(k)]; ok {
		return idx
	}
	ks := string(k)
	idx := uint16(len(*kinds))
	*kinds = append(*kinds, ks)
	km[ks] = idx
	return idx
}

func internNameBytes(pool *[]byte, np map[string]strLoc, name []byte) (uint32, uint32) {
	if len(name) <= 64 {
		if loc, ok := np[string(name)]; ok {
			return loc.off, loc.ln
		}
		off := uint32(len(*pool))
		*pool = append(*pool, name...)
		ln := uint32(len(name))
		if len(np) < 16384 {
			np[string(name)] = strLoc{off: off, ln: ln}
		}
		return off, ln
	}
	off := uint32(len(*pool))
	*pool = append(*pool, name...)
	return off, uint32(len(name))
}

func appendBytes(pool *[]byte, b []byte) (uint32, uint32) {
	off := uint32(len(*pool))
	*pool = append(*pool, b...)
	return off, uint32(len(b))
}

func appendChildRawJSON(pool *[]byte, hasChildren bool, chJSON []byte) (uint32, uint32) {
	if !hasChildren {
		return 0, nullChild
	}
	off := uint32(len(*pool))
	*pool = append(*pool, chJSON...)
	return off, uint32(len(chJSON))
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
		// O(1) tail probe rejects any length-changing ancestor subtree in ~2ns.
		if L >= 64 {
			if a[L-1] != b[L-1] || !bytes.Equal(a[L-16:L], b[L-16:L]) {
				return false
			}
		}
		return bytes.Equal(a, b)
	}
	avail := int64(j.end - j.pos)
	if j.file == nil && L > avail {
		return false
	}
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

func (s *docScanner) trySkipSubtree(parent uint32, parentID []byte, depth int) ([]byte, uint16, bool, error) {
	if s.mode != 3 || (s.js.file == nil && !s.js.eof) || (s.baseFile == nil && s.baseMmap == nil) {
		return nil, 0, false, nil
	}
	// If the file appears globally reformatted (many consecutive byte-skip misses
	// accompanied by format-only offset reuses), throttle subtree memcmp probes
	// to avoid wasted hash lookups and byte compares on every leaf node.
	if s.skipFails >= 64 && s.formatOffsetCt >= 16 && (s.skipFails&1023) != 0 {
		s.skipFails++
		return nil, 0, false, nil
	}

	curOff := s.js.absOff()
	var bp *NodeRec
	var triedCand *NodeRec
	if s.expectedPos >= 1 && int(s.expectedPos) <= len(s.baseIdx.Nodes) {
		cand := &s.baseIdx.Nodes[s.expectedPos-1]
		if !s.baseSeen[cand.Pos] && depth+int(cand.SubtreeDepth) <= 512 {
			triedCand = cand
			if s.matchBaseSubtree(cand, curOff) {
				bp = cand
			}
		}
	}
	if bp == nil {
		if idBytes := s.peekNodeID(); len(idBytes) > 0 {
			if cand := s.baseIdx.LookupIDBytes(idBytes); cand != nil && cand != triedCand && !s.baseSeen[cand.Pos] && depth+int(cand.SubtreeDepth) <= 512 {
				if s.matchBaseSubtree(cand, curOff) {
					bp = cand
				}
			}
		}
	}
	if bp == nil {
		s.skipFails++
		return nil, 0, false, nil
	}
	s.skipFails = 0

	subSize := bp.EndPos - bp.Pos + 1
	newPos := s.count + 1
	newEnd := s.count + subSize
	shift := curOff - bp.Start
	if err := s.js.skipAhead(bp.Stop - bp.Start); err != nil {
		return nil, 0, false, err
	}
	s.count = newEnd
	s.expectedPos = bp.EndPos + 1
	for p := bp.Pos; p <= bp.EndPos; p++ {
		s.baseSeen[p] = true
	}
	bpIDBytes := s.baseIdx.IDBytes(bp)
	if parent == 1 {
		s.pages = append(s.pages, pageInfo{ID: string(bpIDBytes), Name: s.baseIdx.NameStr(bp), Nodes: subSize})
	}
	if !s.structural && (newPos != bp.Pos || newEnd != bp.EndPos || parent != bp.Parent) {
		s.switchToStructural()
	}
	var baseParentIDBytes []byte
	if bp.Parent != 0 {
		baseParentIDBytes = s.baseIdx.IDBytes(&s.baseIdx.Nodes[bp.Parent-1])
	}
	if parent != 0 && len(parentID) == 0 {
		s.deferredParents = append(s.deferredParents, deferredParentCheck{
			parentPos:    parent,
			childID:      string(bpIDBytes),
			childPos:     newPos,
			basePos:      bp.Pos,
			baseParentID: string(baseParentIDBytes),
		})
	} else if !bytes.Equal(parentID, baseParentIDBytes) {
		s.changesBase = append(s.changesBase, ChangeBaseRec{ID: string(bpIDBytes), Pos: newPos, BasePos: bp.Pos, Moved: true})
	}
	if s.structural {
		s.spans = append(s.spans, SpanRec{Pos: newPos, EndPos: newEnd, BasePos: bp.Pos, BaseEnd: bp.EndPos, Shift: shift, RootParent: parent})
	} else {
		for p := bp.Pos; p <= bp.EndPos; p++ {
			s.shiftsArr[p] = shift
		}
	}
	return bpIDBytes, bp.SubtreeDepth, true, nil
}

func (s *docScanner) resolveDeferredParents(parentPos uint32, parentID []byte) {
	if len(s.deferredParents) == 0 {
		return
	}
	keep := s.deferredParents[:0]
	for _, dp := range s.deferredParents {
		if dp.parentPos != parentPos {
			keep = append(keep, dp)
			continue
		}
		if len(parentID) != len(dp.baseParentID) || string(parentID) != dp.baseParentID {
			if dp.alreadyChanged {
				// Mark existing ChangeBaseRec entry as moved if present.
				found := false
				for i := len(s.changesBase) - 1; i >= 0; i-- {
					if s.changesBase[i].Pos == dp.childPos && s.changesBase[i].ID == dp.childID {
						s.changesBase[i].Moved = true
						found = true
						break
					}
				}
				if !found {
					s.changesBase = append(s.changesBase, ChangeBaseRec{ID: dp.childID, Pos: dp.childPos, BasePos: dp.basePos, Moved: true})
				}
			} else {
				s.changesBase = append(s.changesBase, ChangeBaseRec{ID: dp.childID, Pos: dp.childPos, BasePos: dp.basePos, Moved: true})
			}
		}
	}
	s.deferredParents = keep
}

type parPageJob struct {
	idx     int
	raw     []byte
	baseOff int64
}

type parPageOut struct {
	idx      int
	nodes    []NodeRec
	hashes   []byte
	kinds    []string
	strings  []byte
	children []byte
	rootID   string
	rootName string
	maxDepth uint16
	err      error
}

func (s *docScanner) scanPagesParallel(docPos uint32) ([]byte, uint16, error) {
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
				kindMap:  make(map[string]uint16, 32),
				namePool: make(map[string]strLoc, 512),
			}
			ws.initStacks()
			for job := range jobs {
				ws.js = newJSONSliceStream(job.raw, job.baseOff)
				ws.count = 0
				ws.pages = ws.pages[:0]
				estNodes := len(job.raw)/580 + 32
				ws.fullIdx = &BinaryIndex{
					HashLen:  s.hashLen,
					Nodes:    make([]NodeRec, 0, estNodes),
					Hashes:   make([]byte, 0, estNodes*s.hashLen),
					Strings:  make([]byte, 0, estNodes*16),
					Children: make([]byte, 0, estNodes*8),
				}
				clear(ws.kindMap)
				clear(ws.namePool)
				ridBytes, rdepth, err := ws.scanNode(0, nil, 1)
				var rname string
				if err == nil && len(ws.fullIdx.Nodes) > 0 {
					rootRec := &ws.fullIdx.Nodes[len(ws.fullIdx.Nodes)-1]
					rname = string(ws.fullIdx.Strings[rootRec.NameOff : rootRec.NameOff+rootRec.NameLen])
				}
				results <- parPageOut{
					idx:      job.idx,
					nodes:    ws.fullIdx.Nodes,
					hashes:   ws.fullIdx.Hashes,
					kinds:    ws.fullIdx.Kinds,
					strings:  ws.fullIdx.Strings,
					children: ws.fullIdx.Children,
					rootID:   string(ridBytes),
					rootName: rname,
					maxDepth: rdepth,
					err:      err,
				}
			}
		}()
	}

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

	// Pre-allocate exact merged capacities once to avoid repeated growslice memmoves.
	totalNodes, totalStr, totalCh, totalHash := 1, 64, 64, s.hashLen
	for _, po := range collected {
		if po.err != nil {
			return nil, 0, po.err
		}
		totalNodes += len(po.nodes)
		totalStr += len(po.strings)
		totalCh += len(po.children)
		totalHash += len(po.hashes)
	}
	if cap(s.fullIdx.Nodes) < len(s.fullIdx.Nodes)+totalNodes {
		nb := make([]NodeRec, len(s.fullIdx.Nodes), len(s.fullIdx.Nodes)+totalNodes)
		copy(nb, s.fullIdx.Nodes)
		s.fullIdx.Nodes = nb
	}
	if cap(s.fullIdx.Hashes) < len(s.fullIdx.Hashes)+totalHash {
		nb := make([]byte, len(s.fullIdx.Hashes), len(s.fullIdx.Hashes)+totalHash)
		copy(nb, s.fullIdx.Hashes)
		s.fullIdx.Hashes = nb
	}
	if cap(s.fullIdx.Strings) < len(s.fullIdx.Strings)+totalStr {
		nb := make([]byte, len(s.fullIdx.Strings), len(s.fullIdx.Strings)+totalStr)
		copy(nb, s.fullIdx.Strings)
		s.fullIdx.Strings = nb
	}
	if cap(s.fullIdx.Children) < len(s.fullIdx.Children)+totalCh {
		nb := make([]byte, len(s.fullIdx.Children), len(s.fullIdx.Children)+totalCh)
		copy(nb, s.fullIdx.Children)
		s.fullIdx.Children = nb
	}

	chJSON := make([]byte, 0, len(collected)*12+2)
	chJSON = append(chJSON, '[')
	var maxD uint16
	for pi, po := range collected {
		if po.maxDepth+1 > maxD {
			maxD = po.maxDepth + 1
		}
		if pi > 0 {
			chJSON = append(chJSON, ',')
		}
		chJSON = appendJSONString(chJSON, po.rootID)
		kindRemap := make([]uint16, len(po.kinds))
		for ki, ks := range po.kinds {
			kindRemap[ki] = internKindIdx(&s.fullIdx.Kinds, s.kindMap, ks)
		}
		posOff := s.count
		strOff := uint32(len(s.fullIdx.Strings))
		chOff := uint32(len(s.fullIdx.Children))
		s.fullIdx.Strings = append(s.fullIdx.Strings, po.strings...)
		s.fullIdx.Children = append(s.fullIdx.Children, po.children...)
		s.fullIdx.Hashes = append(s.fullIdx.Hashes, po.hashes...)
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
			n.KindIdx = kindRemap[n.KindIdx]
			if n.ChildLen != nullChild {
				n.ChildOff += chOff
			}
			s.fullIdx.Nodes = append(s.fullIdx.Nodes, n)
		}
		nNodes := uint32(len(po.nodes))
		s.count += nNodes
		s.pages = append(s.pages, pageInfo{ID: po.rootID, Name: po.rootName, Nodes: nNodes})
		collected[pi] = parPageOut{}
	}
	chJSON = append(chJSON, ']')
	return chJSON, maxD, nil
}

func (s *docScanner) scanNode(parent uint32, parentID []byte, depth int) ([]byte, uint16, error) {
	if depth > 512 {
		return nil, 0, errors.New("tree too deep")
	}
	if s.js.pos >= s.js.end || s.js.buf[s.js.pos] <= ' ' {
		if err := s.js.skipWS(); err != nil {
			return nil, 0, err
		}
	}
	if s.js.buf[s.js.pos] != '{' {
		return nil, 0, fmt.Errorf("expected { at %d", s.js.absOff())
	}

	if s.mode == 3 && depth > 0 {
		if idB, subD, skipped, err := s.trySkipSubtree(parent, parentID, depth); err != nil {
			return nil, 0, err
		} else if skipped {
			return idB, subD, nil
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
	var idBytes, nameBytes, kindBytes []byte
	hasChildren := false
	var chJSON []byte
	var maxChildDepth uint16
	hadDeferredChildren := false

	s.ensureDepthBufs(depth)
	h := s.getHasher(depth)
	h.Reset()
	ds := s.getNodeDup(depth)
	ds.Reset()

	c, err := s.js.peekByte()
	if err != nil {
		return nil, 0, err
	}
	if c != '}' {
		for {
			kBytes, kBorrowed, err := s.js.readStringSlice(s.keyBuf)
			if err != nil {
				return nil, 0, err
			}
			if !kBorrowed {
				s.keyBuf = kBytes
			}
			var k0, k1 uint64
			if s.useSHA {
				if kBorrowed {
					if !ds.InsertSlice(kBytes) {
						return nil, 0, errors.New("duplicate key")
					}
				} else if !ds.InsertBytes(kBytes) {
					return nil, 0, errors.New("duplicate key")
				}
			} else {
				k0, k1 = wyHash128Bytes(kBytes)
				if kBorrowed {
					if !ds.InsertSliceHashed(kBytes, k0) {
						return nil, 0, errors.New("duplicate key")
					}
				} else if !ds.InsertBytesHashed(kBytes, k0) {
					return nil, 0, errors.New("duplicate key")
				}
			}
			if s.js.pos < s.js.end && s.js.buf[s.js.pos] == ':' {
				s.js.pos++
			} else if err := s.js.expectByte(':'); err != nil {
				return nil, 0, err
			}
			if s.useSHA {
				h.BeginField(kBytes)
			}
			if len(kBytes) == 8 && string(kBytes) == "children" {
				if err := s.js.expectByte('['); err != nil {
					return nil, 0, err
				}
				left = s.js.absOff()
				hasChildren = true
				cc, err := s.js.peekByte()
				if err != nil {
					return nil, 0, err
				}
				if cc == ']' {
					cbuf := s.childJSONBufs[depth][:0]
					cbuf = append(cbuf, '[', ']')
					s.childJSONBufs[depth] = cbuf
					chJSON = cbuf
				} else if s.parPages && depth == 0 && s.mode == 2 {
					chJSON, maxChildDepth, err = s.scanPagesParallel(pos)
					if err != nil {
						return nil, 0, err
					}
				} else {
					if s.mode == 3 && len(idBytes) == 0 {
						hadDeferredChildren = true
					}
					cbuf := s.childJSONBufs[depth][:0]
					cbuf = append(cbuf, '[')
					firstChild := true
					for {
						childID, childDepth, err := s.scanNode(pos, idBytes, depth+1)
						if err != nil {
							return nil, 0, err
						}
						if childDepth+1 > maxChildDepth {
							maxChildDepth = childDepth + 1
						}
						if !firstChild {
							cbuf = append(cbuf, ',')
						}
						firstChild = false
						cbuf = appendJSONStringBytes(cbuf, childID)
						nc, err := s.js.peekByte()
						if err != nil {
							return nil, 0, err
						}
						if nc == ',' {
							s.js.pos++
							continue
						}
						if nc == ']' {
							break
						}
						return nil, 0, errors.New("expected , or ]")
					}
					cbuf = append(cbuf, ']')
					s.childJSONBufs[depth] = cbuf
					chJSON = cbuf
				}
				right = s.js.absOff()
				s.js.pos++
				if s.useSHA {
					h.Write(chJSON)
					h.EndField()
				} else {
					v0, v1 := wyHash128Bytes(chJSON)
					h.AddFieldHashHashed(k0, k1, v0^tagArr0, v1^tagArr1)
				}
			} else {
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
				if s.useSHA {
					var capPtr *[]byte
					if kTag != 0 {
						s.valBuf = s.valBuf[:0]
						capPtr = &s.valBuf
					}
					if err := s.js.scanRawValue(h, capPtr, s.valDups); err != nil {
						return nil, 0, err
					}
					if kTag != 0 {
						var sv string
						if err := parseRawString(s.valBuf, &sv); err != nil {
							return nil, 0, err
						}
						switch kTag {
						case 1:
							s.idBufs[depth] = append(s.idBufs[depth][:0], sv...)
							idBytes = s.idBufs[depth]
						case 2:
							s.nameBufs[depth] = append(s.nameBufs[depth][:0], sv...)
							nameBytes = s.nameBufs[depth]
						case 3:
							s.kindBufs[depth] = append(s.kindBufs[depth][:0], sv...)
							kindBytes = s.kindBufs[depth]
						}
					}
					h.EndField()
				} else if kTag != 0 {
					if s.js.pos < s.js.end && s.js.buf[s.js.pos] == ' ' {
						s.js.pos++
					}
					vc, err := s.js.peekByte()
					if err != nil {
						return nil, 0, err
					}
					if vc == 'n' {
						if err := s.js.skipLitFast("null"); err != nil {
							return nil, 0, err
						}
						h.AddFieldHashHashed(k0, k1, litNull0, litNull1)
					} else if vc == '"' {
						vBytes, vBorrowed, err := s.js.readStringSlice(s.valBuf[:0])
						if err != nil {
							return nil, 0, err
						}
						if !vBorrowed {
							s.valBuf = vBytes
						}
						v0, v1 := wyHash128Bytes(vBytes)
						h.AddFieldHashHashed(k0, k1, v0^tagStr0, v1^tagStr1)
						switch kTag {
						case 1:
							if vBorrowed {
								idBytes = vBytes
							} else {
								s.idBufs[depth] = append(s.idBufs[depth][:0], vBytes...)
								idBytes = s.idBufs[depth]
							}
						case 2:
							if vBorrowed {
								nameBytes = vBytes
							} else {
								s.nameBufs[depth] = append(s.nameBufs[depth][:0], vBytes...)
								nameBytes = s.nameBufs[depth]
							}
						case 3:
							if vBorrowed {
								kindBytes = vBytes
							} else {
								s.kindBufs[depth] = append(s.kindBufs[depth][:0], vBytes...)
								kindBytes = s.kindBufs[depth]
							}
						}
					} else {
						return nil, 0, fmt.Errorf("expected string for node metadata at %d", s.js.absOff())
					}
				} else {
					v0, v1, err := s.js.hashNormalizedValue(s.valDups, 0, &s.valBuf)
					if err != nil {
						return nil, 0, err
					}
					h.AddFieldHashHashed(k0, k1, v0, v1)
				}
			}
			nc, err := s.js.peekByte()
			if err != nil {
				return nil, 0, err
			}
			if nc == ',' {
				s.js.pos++
				if s.js.pos < s.js.end && s.js.buf[s.js.pos] == ' ' {
					s.js.pos++
				}
				continue
			}
			if nc == '}' {
				break
			}
			return nil, 0, fmt.Errorf("expected , or } at %d", s.js.absOff())
		}
	}
	s.js.pos++
	end := s.js.absOff()

	if len(idBytes) == 0 || len(kindBytes) == 0 || (depth == 0 && string(kindBytes) != "DOCUMENT") {
		return nil, 0, errors.New("invalid node")
	}
	if hadDeferredChildren {
		s.resolveDeferredParents(pos, idBytes)
	}
	if left == 0 {
		left = end
		right = end
	}
	last := s.count
	sum := h.Sum(s.hashBuf[:0])

	if parent == 1 {
		s.pages = append(s.pages, pageInfo{ID: string(idBytes), Name: string(nameBytes), Nodes: last - pos + 1})
	}

	switch s.mode {
	case 0:
		b := s.outBuf[:0]
		b = append(b, '[')
		b = strconv.AppendUint(b, uint64(pos), 10)
		b = append(b, ',')
		b = strconv.AppendUint(b, uint64(last), 10)
		b = append(b, ',')
		b = appendJSONStringBytes(b, idBytes)
		b = append(b, ',')
		b = strconv.AppendUint(b, uint64(parent), 10)
		b = append(b, ',')
		b = appendJSONStringBytes(b, nameBytes)
		b = append(b, ',')
		b = appendJSONStringBytes(b, kindBytes)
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
		if !hasChildren {
			b = append(b, "null"...)
		} else {
			b = append(b, chJSON...)
		}
		b = append(b, ']', '\n')
		s.outBuf = b
		if _, err := s.bw.Write(b); err != nil {
			return nil, 0, err
		}

	case 1:
		hasCh := uint8(0)
		var chBytes []byte
		if hasChildren {
			hasCh = 1
			chBytes = chJSON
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
		binary.LittleEndian.PutUint32(hdr[48:52], uint32(len(idBytes)))
		binary.LittleEndian.PutUint32(hdr[52:56], uint32(len(nameBytes)))
		binary.LittleEndian.PutUint32(hdr[56:60], uint32(len(kindBytes)))
		binary.LittleEndian.PutUint32(hdr[60:64], uint32(len(chBytes)))
		s.bw.Write(hdr[:64])
		s.bw.Write(sum)
		s.bw.Write(idBytes)
		s.bw.Write(nameBytes)
		s.bw.Write(kindBytes)
		if len(chBytes) > 0 {
			s.bw.Write(chBytes)
		}

	case 2:
		idOff, idLen := appendBytes(&s.fullIdx.Strings, idBytes)
		nmOff, nmLen := internNameBytes(&s.fullIdx.Strings, s.namePool, nameBytes)
		kdIdx := internKindIdxBytes(&s.fullIdx.Kinds, s.kindMap, kindBytes)
		chOff, chLen := appendChildRawJSON(&s.fullIdx.Children, hasChildren, chJSON)
		rec := NodeRec{
			Pos: pos, EndPos: last, Parent: parent,
			IDOff: idOff, IDLen: idLen, NameOff: nmOff, NameLen: nmLen,
			KindIdx: kdIdx, ChildOff: chOff, ChildLen: chLen,
			Start: start, PrefixEnd: left, SuffixStart: right, Stop: end, SubtreeDepth: maxChildDepth,
		}
		s.fullIdx.Nodes = append(s.fullIdx.Nodes, rec)
		s.fullIdx.Hashes = append(s.fullIdx.Hashes, sum[:s.hashLen]...)

	case 3:
		var prior *NodeRec
		if !s.structural && int(pos) <= len(s.baseIdx.Nodes) {
			cand := &s.baseIdx.Nodes[pos-1]
			if bytes.Equal(s.baseIdx.IDBytes(cand), idBytes) {
				prior = cand
			}
		}
		if prior == nil {
			prior = s.baseIdx.LookupIDBytes(idBytes)
		}
		var shift int64
		if prior != nil {
			s.baseSeen[prior.Pos] = true
			shift = start - prior.Start
		}
		if !s.structural && (prior == nil || prior.Pos != pos || prior.EndPos != last || prior.Parent != parent) {
			s.switchToStructural()
		}
		var baseParentIDBytes []byte
		if prior != nil && prior.Parent != 0 {
			baseParentIDBytes = s.baseIdx.IDBytes(&s.baseIdx.Nodes[prior.Parent-1])
		}
		hashSame := prior != nil && bytes.Equal(sum[:s.hashLen], s.baseIdx.HashAt(int(prior.Pos-1)))
		offsetsSame := prior != nil && left == prior.PrefixEnd+shift && right == prior.SuffixStart+shift && end == prior.Stop+shift

		parentMoved := false
		deferParent := false
		if prior != nil {
			if parent != 0 && len(parentID) == 0 {
				deferParent = true
			} else {
				parentMoved = !bytes.Equal(parentID, baseParentIDBytes)
			}
		}
		if prior == nil || !hashSame || parentMoved {
			var bpos uint32
			if prior != nil {
				bpos = prior.Pos
			}
			s.changesBase = append(s.changesBase, ChangeBaseRec{ID: string(idBytes), Pos: pos, BasePos: bpos, Moved: parentMoved})
		}
		if deferParent {
			s.deferredParents = append(s.deferredParents, deferredParentCheck{
				parentPos:      parent,
				childID:        string(idBytes),
				childPos:       pos,
				basePos:        prior.Pos,
				baseParentID:   string(baseParentIDBytes),
				alreadyChanged: !hashSame,
			})
		}

		if prior != nil && hashSame {
			if !s.structural {
				s.shiftsArr[pos] = shift
				if !offsetsSame {
					if s.formatOffsetCt == 16 && cap(s.offsets) < len(s.baseIdx.Nodes) {
						nb := make([]OffsetRec, len(s.offsets), len(s.baseIdx.Nodes))
						copy(nb, s.offsets)
						s.offsets = nb
					}
					s.offsets = append(s.offsets, OffsetRec{
						Pos: pos, Start: start, PrefixEnd: left, SuffixStart: right, Stop: end,
					})
					s.formatOffsetCt++
				}
				return idBytes, maxChildDepth, nil
			}
			if last-pos == prior.EndPos-prior.Pos {
				s.spans = append(s.spans, SpanRec{
					Pos: pos, EndPos: pos, BasePos: prior.Pos, BaseEnd: prior.Pos,
					Shift: shift, RootParent: parent,
				})
				if !offsetsSame {
					if s.formatOffsetCt == 16 && cap(s.offsets) < len(s.baseIdx.Nodes) {
						nb := make([]OffsetRec, len(s.offsets), len(s.baseIdx.Nodes))
						copy(nb, s.offsets)
						s.offsets = nb
					}
					s.offsets = append(s.offsets, OffsetRec{
						Pos: pos, Start: start, PrefixEnd: left, SuffixStart: right, Stop: end,
					})
					s.formatOffsetCt++
				}
				return idBytes, maxChildDepth, nil
			}
		}

		if !s.structural {
			s.shiftsArr[pos] = shift
		}
		s.overridesCt++
		if s.maxOvLimit > 0 && s.overridesCt > s.maxOvLimit {
			return nil, 0, errNewBase
		}
		idOff, idLen := appendBytes(&s.ovStrings, idBytes)
		nmOff, nmLen := internNameBytes(&s.ovStrings, s.ovNamePool, nameBytes)
		kdIdx := internKindIdxBytes(&s.ovKinds, s.ovKindMap, kindBytes)
		chOff, chLen := appendChildRawJSON(&s.ovChildren, hasChildren, chJSON)
		rec := NodeRec{
			Pos: pos, EndPos: last, Parent: parent,
			IDOff: idOff, IDLen: idLen, NameOff: nmOff, NameLen: nmLen,
			KindIdx: kdIdx, ChildOff: chOff, ChildLen: chLen,
			Start: start, PrefixEnd: left, SuffixStart: right, Stop: end, SubtreeDepth: maxChildDepth,
		}
		s.overrides = append(s.overrides, rec)
		s.ovHashes = append(s.ovHashes, sum[:s.hashLen]...)
	}

	return idBytes, maxChildDepth, nil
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
				if _, _, err := s.scanNode(0, nil, 0); err != nil {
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

const (
	ddlNodes     = `CREATE TABLE nodes(pos INTEGER PRIMARY KEY, endpos INTEGER, id TEXT NOT NULL, parent INTEGER, name TEXT, kind TEXT, hash BLOB, start INTEGER, prefix_end INTEGER, suffix_start INTEGER, stop INTEGER, children BLOB)`
	ddlNodeIDs   = `CREATE UNIQUE INDEX node_ids ON nodes(id)`
	ddlShifts    = `CREATE TABLE shifts(pos INTEGER PRIMARY KEY, delta INTEGER)`
	ddlSpans     = `CREATE TABLE spans(pos INTEGER PRIMARY KEY, endpos INTEGER, base_pos INTEGER, base_end INTEGER, shift INTEGER, root_parent INTEGER)`
	ddlSpansBase = `CREATE UNIQUE INDEX spans_base ON spans(base_pos)`
	ddlOffsets   = `CREATE TABLE offsets(pos INTEGER PRIMARY KEY, start INTEGER, prefix_end INTEGER, suffix_start INTEGER, stop INTEGER)`
	ddlChanges   = `CREATE TABLE changes(seq INTEGER PRIMARY KEY, data BLOB)`
)

func writeNodesTable(sw *sqlWriter, nodes []NodeRec, hashes []byte, kinds []string, stringsBuf, childrenBuf []byte, hashLen int) error {
	var recBuf []byte
	var vals [12]sqlVal
	idx := 0
	_, err := sw.WriteTable("nodes", ddlNodes, func() (int64, []byte, bool) {
		if idx >= len(nodes) {
			return 0, nil, false
		}
		i := idx
		n := &nodes[i]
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
		vals[5] = svText(kinds[n.KindIdx])
		vals[6] = svBlob(hashes[i*hashLen : (i+1)*hashLen])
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

func coalesceSpans(spans []SpanRec, base *BinaryIndex) []SpanRec {
	if len(spans) <= 1 {
		return spans
	}
	sort.Slice(spans, func(i, j int) bool { return spans[i].Pos < spans[j].Pos })
	out := spans[:1]
	for i := 1; i < len(spans); i++ {
		cur := spans[i]
		prev := &out[len(out)-1]
		deltaPos := int64(prev.Pos) - int64(prev.BasePos)
		if prev.EndPos+1 == cur.Pos &&
			prev.BaseEnd+1 == cur.BasePos &&
			prev.Shift == cur.Shift {
			expectedParent := uint32(int64(base.Nodes[cur.BasePos-1].Parent) + deltaPos)
			if cur.RootParent == expectedParent {
				prev.EndPos = cur.EndPos
				prev.BaseEnd = cur.BaseEnd
				continue
			}
		}
		out = append(out, cur)
	}
	return out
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

	var bm *mmapFile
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
		if sc.baseMmap == nil || !js.eof {
			sc.cmpBufA = make([]byte, 64<<10)
			sc.cmpBufB = make([]byte, 64<<10)
		}
		sc.expectedPos = 1
		sc.ovKindMap = make(map[string]uint16, 32)
		sc.ovNamePool = make(map[string]strLoc, 64)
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
		sc.kindMap = make(map[string]uint16, 32)
		sc.namePool = make(map[string]strLoc, 1024)
		sc.fullIdx = &BinaryIndex{HashLen: hashLen}
		// Avoid repeated growth and copying of large streamed indexes.
		if rm.data == nil {
			if fi, err := rm.f.Stat(); err == nil && fi.Size() > maxMmapBytes {
				hint := int(min(fi.Size()/640, 200000))
				sc.fullIdx.Nodes = make([]NodeRec, 0, hint)
				sc.fullIdx.Hashes = make([]byte, 0, hint*hashLen)
			}
		}
		if len(rm.data) >= 2<<20 && runtime.GOMAXPROCS(0) >= 2 {
			sc.parPages = true
		}
	}

	meta, err := sc.scanDocument()
	// Release raw/base mmaps promptly before writing SQLite/binary outputs to minimize peak RSS.
	rm.Close()
	if bm != nil {
		bm.Close()
	}
	sc.js = nil
	sc.baseMmap = nil
	sc.baseFile = nil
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
		oldHashes := sc.fullIdx.Hashes
		// Completion order is postorder. Permute records and their paired
		// hashes in place to avoid a second full index at peak memory.
		var scratch [32]byte
		for i := range nodes {
			for int(nodes[i].Pos) != i+1 {
				j := int(nodes[i].Pos) - 1
				if j < 0 || j >= len(nodes) || nodes[j].Pos == nodes[i].Pos {
					return nil, 1, errors.New("invalid node position")
				}
				nodes[i], nodes[j] = nodes[j], nodes[i]
				a := oldHashes[i*hashLen : (i+1)*hashLen]
				b := oldHashes[j*hashLen : (j+1)*hashLen]
				copy(scratch[:], a)
				copy(a, b)
				copy(b, scratch[:])
			}
		}
		sc.fullIdx.Version = meta["version"]
		sc.fullIdx.LastModified = meta["lastModified"]
		sc.fullIdx.BuildHT()

		var wg sync.WaitGroup
		var errDB, errIdx error
		wg.Add(1)
		go func() {
			defer wg.Done()
			var sw *sqlWriter
			var e error
			if len(sc.fullIdx.Nodes) < 512 {
				sw, e = newSmallSQLWriter(p.OutDB)
			} else {
				sw, e = newSQLWriter(p.OutDB)
			}
			if e != nil {
				errDB = e
				return
			}
			if e := writeNodesTable(sw, sc.fullIdx.Nodes, sc.fullIdx.Hashes, sc.fullIdx.Kinds, sc.fullIdx.Strings, sc.fullIdx.Children, sc.hashLen); e != nil {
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
		resMap := map[string]any{
			"version":      meta["version"],
			"lastModified": meta["lastModified"],
			"indexMode":    "full",
			"reusedNodes":  0,
			"nodes":        sc.count,
			"pages":        sc.pages,
		}
		largeFull := len(sc.fullIdx.Nodes) >= 10000
		sc.fullIdx = nil
		sc.kindMap = nil
		sc.namePool = nil
		nodes = nil
		oldHashes = nil
		if largeFull {
			runtime.GC()
		}
		return resMap, 0, nil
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

	// Sort overrides and keep OvHashes in sync.
	ovOrder := make([]int, len(sc.overrides))
	for i := range ovOrder {
		ovOrder[i] = i
	}
	sort.Slice(ovOrder, func(i, j int) bool { return sc.overrides[ovOrder[i]].Pos < sc.overrides[ovOrder[j]].Pos })
	sortedOv := make([]NodeRec, len(sc.overrides))
	sortedOvHashes := make([]byte, len(sc.overrides)*sc.hashLen)
	for i, orig := range ovOrder {
		sortedOv[i] = sc.overrides[orig]
		copy(sortedOvHashes[i*sc.hashLen:(i+1)*sc.hashLen], sc.ovHashes[orig*sc.hashLen:(orig+1)*sc.hashLen])
	}

	if len(sc.offsets) > 1 {
		sort.Slice(sc.offsets, func(i, j int) bool { return sc.offsets[i].Pos < sc.offsets[j].Pos })
	}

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
		Kinds:           sc.ovKinds,
		Overrides:       sortedOv,
		OvHashes:        sortedOvHashes,
		Strings:         sc.ovStrings,
		Children:        sc.ovChildren,
		Offsets:         sc.offsets,
		ChangesFromBase: sc.changesBase,
	}
	var modeStr string
	if sc.structural {
		modeStr = "structural"
		di.Mode = 2
		di.Spans = coalesceSpans(sc.spans, sc.baseIdx)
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

	var sw *sqlWriter
	if len(di.Overrides) < 512 && len(di.Offsets) < 512 && len(di.Spans) < 512 {
		sw, err = newSmallSQLWriter(p.OutDB)
	} else {
		sw, err = newSQLWriter(p.OutDB)
	}
	if err != nil {
		return nil, 1, err
	}
	if err := writeNodesTable(sw, di.Overrides, di.OvHashes, di.Kinds, di.Strings, di.Children, di.HashLen); err != nil {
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
	if len(di.Offsets) > 0 {
		var recBuf []byte
		var vals [5]sqlVal
		i := 0
		if _, err := sw.WriteTable("offsets", ddlOffsets, func() (int64, []byte, bool) {
			if i >= len(di.Offsets) {
				return 0, nil, false
			}
			o := di.Offsets[i]
			i++
			vals[0] = svNull()
			vals[1] = svInt(o.Start)
			vals[2] = svInt(o.PrefixEnd)
			vals[3] = svInt(o.SuffixStart)
			vals[4] = svInt(o.Stop)
			recBuf = encodeSQLRecord(recBuf, vals[:])
			return int64(o.Pos), recBuf, true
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
