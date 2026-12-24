package main

import (
	"bufio"
	"bytes"
	"compress/gzip"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"hash"
	"io"
	"os"
	"sort"
	"sync"
)

type parsedChangeMeta struct {
	id         []byte
	change     []byte
	afterSide  bool
	nodeName   []byte
	nodeType   []byte
	beforePath [][2][]byte
	afterPath  [][2][]byte
}

func parseSummaryInto(p *pyParser, outName, outType *[]byte, outPath *[][2][]byte) (bool, error) {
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
		kb, err := p.parseStrBytes()
		if err != nil {
			return false, err
		}
		p.skipWS()
		p.pos++ // ':'
		p.skipWS()
		switch string(kb) {
		case "name":
			if outName != nil {
				s, err := p.parseStrBytes()
				if err != nil {
					return false, err
				}
				*outName = s
			} else if err := p.skipRawVal(); err != nil {
				return false, err
			}
		case "type":
			if outType != nil {
				s, err := p.parseStrBytes()
				if err != nil {
					return false, err
				}
				*outType = s
			} else if err := p.skipRawVal(); err != nil {
				return false, err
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
				pid, err := p.parseStrBytes()
				if err != nil {
					return false, err
				}
				p.skipWS()
				p.pos++ // ','
				p.skipWS()
				pname, err := p.parseStrBytes()
				if err != nil {
					return false, err
				}
				p.skipWS()
				p.pos++ // ']'
				*outPath = append(*outPath, [2][]byte{pid, pname})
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
	m.id = nil
	m.change = nil
	m.afterSide = false
	m.nodeName = nil
	m.nodeType = nil
	m.beforePath = m.beforePath[:0]
	m.afterPath = m.afterPath[:0]
	p := pyParser{b: raw}
	p.skipWS()
	if p.pos >= len(raw) || raw[p.pos] != '{' {
		return errors.New("expected {")
	}
	p.pos++
	var bName, bType, aName, aType []byte
	var hasAfter bool
	for {
		p.skipWS()
		if p.pos < len(raw) && raw[p.pos] == '}' {
			break
		}
		kb, err := p.parseStrBytes()
		if err != nil {
			return err
		}
		p.skipWS()
		p.pos++ // ':'
		p.skipWS()
		switch string(kb) {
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
			s, err := p.parseStrBytes()
			if err != nil {
				return err
			}
			m.change = s
		case "id":
			s, err := p.parseStrBytes()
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

func bytesInSlice(target []byte, list [][]byte) bool {
	for _, s := range list {
		if bytes.Equal(target, s) {
			return true
		}
	}
	return false
}

func summaryPathMatches(p *pyParser, selBytes [][]byte) (bool, error) {
	p.skipWS()
	if p.pos < len(p.b) && p.b[p.pos] == 'n' {
		p.pos += 4
		return false, nil
	}
	if p.pos >= len(p.b) || p.b[p.pos] != '{' {
		return false, errors.New("expected {")
	}
	p.pos++
	matched := false
	for {
		p.skipWS()
		if p.pos < len(p.b) && p.b[p.pos] == '}' {
			p.pos++
			return matched, nil
		}
		kb, err := p.parseStrBytes()
		if err != nil {
			return false, err
		}
		p.skipWS()
		p.pos++ // ':'
		p.skipWS()
		if !matched && string(kb) == "path" {
			if p.b[p.pos] != '[' {
				return false, errors.New("expected [")
			}
			p.pos++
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
				pid, err := p.parseStrBytes()
				if err != nil {
					return false, err
				}
				if bytesInSlice(pid, selBytes) {
					matched = true
				}
				p.skipWS()
				p.pos++ // ','
				p.skipWS()
				if err := p.skipRawVal(); err != nil {
					return false, err
				}
				p.skipWS()
				p.pos++ // ']'
				p.skipWS()
				if p.b[p.pos] == ',' {
					p.pos++
				}
			}
		} else {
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

// matchFilterRow checks whether a change JSON row matches any selected ID (node id or before/after path)
// using zero heap allocations on unescaped JSON strings.
func matchFilterRow(raw []byte, selBytes [][]byte) (uint8, bool, error) {
	p := pyParser{b: raw}
	p.skipWS()
	if p.pos >= len(raw) || raw[p.pos] != '{' {
		return 0, false, errors.New("expected {")
	}
	p.pos++
	var kind uint8
	matched := false
	for {
		p.skipWS()
		if p.pos < len(raw) && raw[p.pos] == '}' {
			break
		}
		kb, err := p.parseStrBytes()
		if err != nil {
			return 0, false, err
		}
		p.skipWS()
		p.pos++ // ':'
		p.skipWS()
		switch string(kb) {
		case "after", "before":
			if !matched {
				m, err := summaryPathMatches(&p, selBytes)
				if err != nil {
					return 0, false, err
				}
				if m {
					matched = true
				}
			} else if err := p.skipRawVal(); err != nil {
				return 0, false, err
			}
		case "change":
			cb, err := p.parseStrBytes()
			if err != nil {
				return 0, false, err
			}
			switch string(cb) {
			case "added":
				kind = 1
			case "removed":
				kind = 2
			case "modified":
				kind = 3
			}
		case "id":
			if !matched {
				idb, err := p.parseStrBytes()
				if err != nil {
					return 0, false, err
				}
				if bytesInSlice(idb, selBytes) {
					matched = true
				}
			} else if err := p.skipRawVal(); err != nil {
				return 0, false, err
			}
		default:
			if err := p.skipRawVal(); err != nil {
				return 0, false, err
			}
		}
		p.skipWS()
		if p.pos < len(raw) && raw[p.pos] == ',' {
			p.pos++
		}
	}
	return kind, matched, nil
}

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
		va, vb, _, err := OpenVersionPairCached(p.DirA, p.DirB)
		if err != nil {
			return nil, 1, err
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
	selBytes := make([][]byte, 0, len(p.IDs))
	needles := make([][]byte, 0, len(p.IDs))
	for _, id := range p.IDs {
		if id != "" {
			selBytes = append(selBytes, []byte(id))
			needles = append(needles, []byte(`"`+id+`"`))
		}
	}

	matchedArena := make([]byte, 0, 64<<10)
	matchedSpans := make([][2]uint32, 0, 256)
	var added, removed, modified int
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
		kind, ok, err := matchFilterRow(data, selBytes)
		if err != nil {
			return err
		}
		if !ok {
			return nil
		}
		switch kind {
		case 1:
			added++
		case 2:
			removed++
		case 3:
			modified++
		}
		off := uint32(len(matchedArena))
		matchedArena = append(matchedArena, data...)
		matchedSpans = append(matchedSpans, [2]uint32{off, uint32(len(data))})
		return nil
	})
	if err != nil {
		return nil, 1, err
	}

	var sw *sqlWriter
	if len(matchedSpans) < 512 {
		sw, err = newSmallSQLWriter(p.Out)
	} else {
		sw, err = newSQLWriter(p.Out)
	}
	if err != nil {
		return nil, 1, err
	}
	idx := 0
	var recBuf []byte
	var vals [2]sqlVal
	if _, err := sw.WriteTable("changes", ddlChanges, func() (int64, []byte, bool) {
		if idx >= len(matchedSpans) {
			return 0, nil, false
		}
		sp := matchedSpans[idx]
		idx++
		vals[0] = svNull()
		vals[1] = svBlob(matchedArena[sp[0] : sp[0]+sp[1]])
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
	first int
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

type groupCounter struct {
	entries []groupEntry
	byID    map[string]int
	extra   map[groupKey]int
	nullIdx int // -1 if not yet seen
}

func newGroupCounter() *groupCounter {
	return &groupCounter{
		byID:    make(map[string]int, 64),
		nullIdx: -1,
	}
}

func (g *groupCounter) addNull() {
	if g.nullIdx >= 0 {
		g.entries[g.nullIdx].count++
		return
	}
	g.nullIdx = len(g.entries)
	g.entries = append(g.entries, groupEntry{
		k:     groupKey{has: false},
		count: 1,
		first: g.nullIdx,
	})
}

func (g *groupCounter) add(idBytes, nameBytes []byte) {
	if idx, ok := g.byID[string(idBytes)]; ok {
		e := &g.entries[idx]
		// Fast path: raw nameBytes matches existing truncated name (ASCII <= 100 bytes covers >99.9%).
		if len(nameBytes) <= 100 && len(e.k.name) == len(nameBytes) && string(nameBytes) == e.k.name {
			e.count++
			return
		}
		tname := truncateRunes(string(nameBytes), 100)
		if e.k.name == tname {
			e.count++
			return
		}
		k := groupKey{has: true, id: e.k.id, name: tname}
		if g.extra == nil {
			g.extra = make(map[groupKey]int)
		}
		if eidx, ok := g.extra[k]; ok {
			g.entries[eidx].count++
			return
		}
		eidx := len(g.entries)
		g.extra[k] = eidx
		g.entries = append(g.entries, groupEntry{k: k, count: 1, first: eidx})
		return
	}
	idStr := string(idBytes)
	nameStr := truncateRunes(string(nameBytes), 100)
	idx := len(g.entries)
	g.byID[idStr] = idx
	g.entries = append(g.entries, groupEntry{
		k:     groupKey{has: true, id: idStr, name: nameStr},
		count: 1,
		first: idx,
	})
}

// topGroups mirrors Python collections.Counter.most_common(30):
// descending count, with ties broken by first-seen insertion order.
func (g *groupCounter) topGroups() map[string]any {
	list := g.entries
	total := 0
	for i := range list {
		total += list[i].count
	}
	sort.Slice(list, func(i, j int) bool {
		if list[i].count != list[j].count {
			return list[i].count > list[j].count
		}
		return list[i].first < list[j].first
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

var aggGzipPool = sync.Pool{
	New: func() any {
		w, _ := gzip.NewWriterLevel(io.Discard, gzip.BestSpeed)
		return w
	},
}

var aggBufPool = sync.Pool{
	New: func() any {
		return bufio.NewWriterSize(io.Discard, 64<<10)
	},
}

func execAggregate(p aggParams) (map[string]any, error) {
	va, vb, _, err := OpenVersionPairCached(p.DirA, p.DirB)
	if err != nil {
		return nil, err
	}
	trees := [2]*VersionView{va, vb}
	kindCache := [2]map[string]string{make(map[string]string, 1024), make(map[string]string, 1024)}
	getKind := func(side int, nid []byte) string {
		if k, ok := kindCache[side][string(nid)]; ok {
			return k
		}
		var k string
		idStr := string(nid)
		if n, ok := trees[side].ByID(idStr); ok {
			k = n.Kind
		}
		if len(kindCache[side]) < 16384 {
			kindCache[side][idStr] = k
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
	gz := aggGzipPool.Get().(*gzip.Writer)
	gz.Reset(hw)
	defer func() {
		gz.Reset(io.Discard)
		aggGzipPool.Put(gz)
	}()
	gzBuf := aggBufPool.Get().(*bufio.Writer)
	gzBuf.Reset(gz)
	defer func() {
		gzBuf.Reset(io.Discard)
		aggBufPool.Put(gzBuf)
	}()

	frames := newGroupCounter()
	components := newGroupCounter()
	kindPtrs := make(map[string]*int, 4)
	typePtrs := make(map[string]*int, 16)
	totalRows := 0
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
		if cp, ok := kindPtrs[string(meta.change)]; ok {
			*cp++
		} else {
			v := 1
			kindPtrs[string(meta.change)] = &v
		}
		if cp, ok := typePtrs[string(meta.nodeType)]; ok {
			*cp++
		} else {
			v := 1
			typePtrs[string(meta.nodeType)] = &v
		}
		totalRows++

		var frameID, frameName, compID, compName []byte
		hasFrame := false
		hasComp := false
		switch string(meta.nodeType) {
		case "FRAME":
			hasFrame = true
			frameID = meta.id
			frameName = meta.nodeName
		case "COMPONENT", "COMPONENT_SET", "INSTANCE":
			hasComp = true
			compID = meta.id
			compName = meta.nodeName
		}
		if !hasFrame || !hasComp {
			for i := len(path) - 1; i >= 0; i-- {
				pt := path[i]
				pk := getKind(side, pt[0])
				if !hasFrame && pk == "FRAME" {
					hasFrame = true
					frameID = pt[0]
					frameName = pt[1]
				}
				if !hasComp && (pk == "COMPONENT" || pk == "COMPONENT_SET" || pk == "INSTANCE") {
					hasComp = true
					compID = pt[0]
					compName = pt[1]
				}
				if hasFrame && hasComp {
					break
				}
			}
		}
		if hasFrame {
			frames.add(frameID, frameName)
		} else {
			frames.addNull()
		}
		if hasComp {
			components.add(compID, compName)
		} else {
			components.addNull()
		}
		if _, err := gzBuf.Write(raw); err != nil {
			return err
		}
		return gzBuf.WriteByte('\n')
	})
	if err != nil {
		return nil, err
	}
	if err := gzBuf.Flush(); err != nil {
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
	kinds := make(map[string]int, len(kindPtrs))
	for k, v := range kindPtrs {
		kinds[k] = *v
	}
	types := make(map[string]int, len(typePtrs))
	for k, v := range typePtrs {
		types[k] = *v
	}
	return map[string]any{
		"rows":        p.Expected,
		"byChange":    kinds,
		"byNodeType":  types,
		"byFrame":     frames.topGroups(),
		"byComponent": components.topGroups(),
		"sha256":      hex.EncodeToString(hw.h.Sum(nil)),
		"bytes":       hw.n,
	}, nil
}
