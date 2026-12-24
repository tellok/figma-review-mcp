package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"math"
	"os"
	"path/filepath"
	"runtime"
	"sort"
	"strconv"
	"strings"
	"sync"
	"unicode/utf8"
)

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

// parseTopRawFields scans only top-level keys and raw JSON value slices.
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

	// Direct scan for independent full indexes with positional hint + seenB bitset.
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
					out = append(out, candItem{id: string(idB), oldOK: true, oldN: va.resolveFromBase(int(pos-1), na.Pos, na.EndPos, na.Parent, 0)})
					continue
				}
				if fullA {
					seenB[nb.Pos] = true
					matchedB++
				}
				hashSame := hLen > 0 && bytes.Equal(baseA.HashAt(int(pos-1)), baseB.HashAt(int(nb.Pos-1)))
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
						oldN: va.resolveFromBase(int(pos-1), na.Pos, na.EndPos, na.Parent, 0),
						newN: vb.resolveFromBase(int(nb.Pos-1), nb.Pos, nb.EndPos, nb.Parent, 0),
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
					out = append(out, candItem{id: string(idB), newOK: true, newN: vb.resolveFromBase(int(pos-1), nb.Pos, nb.EndPos, nb.Parent, 0)})
					continue
				}
				na := baseA.LookupIDBytes(idB)
				if na == nil {
					out = append(out, candItem{id: string(idB), newOK: true, newN: vb.resolveFromBase(int(pos-1), nb.Pos, nb.EndPos, nb.Parent, 0)})
					continue
				}
				if inRanges(na.Pos, rangesA) {
					continue
				}
				hashSame := hLen > 0 && bytes.Equal(baseA.HashAt(int(na.Pos-1)), baseB.HashAt(int(pos-1)))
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
						oldN: va.resolveFromBase(int(na.Pos-1), na.Pos, na.EndPos, na.Parent, 0),
						newN: vb.resolveFromBase(int(pos-1), nb.Pos, nb.EndPos, nb.Parent, 0),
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

	var sw *sqlWriter
	if len(results) < 512 {
		sw, err = newSmallSQLWriter(p.Out)
	} else {
		sw, err = newSQLWriter(p.Out)
	}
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
