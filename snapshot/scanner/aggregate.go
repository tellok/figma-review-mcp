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
				s, err := p.parseStr()
				if err != nil {
					return false, err
				}
				*outName = s
			} else if err := p.skipRawVal(); err != nil {
				return false, err
			}
		case "type":
			if outType != nil {
				s, err := p.parseStr()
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

type groupStat struct {
	count int
	first int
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

// topGroups mirrors Python collections.Counter.most_common(30):
// descending count, with ties broken by first-seen insertion order.
func topGroups(m map[groupKey]groupStat) map[string]any {
	list := make([]groupEntry, 0, len(m))
	total := 0
	for k, st := range m {
		list = append(list, groupEntry{k: k, count: st.count, first: st.first})
		total += st.count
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

func execAggregate(p aggParams) (map[string]any, error) {
	va, vb, _, err := OpenVersionPairCached(p.DirA, p.DirB)
	if err != nil {
		return nil, err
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
	gz := aggGzipPool.Get().(*gzip.Writer)
	gz.Reset(hw)
	defer func() {
		gz.Reset(io.Discard)
		aggGzipPool.Put(gz)
	}()

	frames := make(map[groupKey]groupStat)
	components := make(map[groupKey]groupStat)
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
		if st, ok := frames[frame]; ok {
			st.count++
			frames[frame] = st
		} else {
			frames[frame] = groupStat{count: 1, first: len(frames)}
		}
		if st, ok := components[comp]; ok {
			st.count++
			components[comp] = st
		} else {
			components[comp] = groupStat{count: 1, first: len(components)}
		}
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
