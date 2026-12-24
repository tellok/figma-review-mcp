package main

import (
	"bufio"
	"encoding/binary"
	"errors"
	"io"
	"os"
	"sync"
)

const (
	sqlDefaultPageSize = 8192
	sqlSmallPageSize   = 4096
)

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
	pageSize   int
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
	return newSQLWriterWithPageSize(path, sqlDefaultPageSize)
}

func newSmallSQLWriter(path string) (*sqlWriter, error) {
	return newSQLWriterWithPageSize(path, sqlSmallPageSize)
}

func newSQLWriterWithPageSize(path string, pageSize int) (*sqlWriter, error) {
	f, err := os.Create(path)
	if err != nil {
		return nil, err
	}
	bufSz := 256 << 10
	if pageSize <= sqlSmallPageSize {
		bufSz = 64 << 10
	}
	bw := bufio.NewWriterSize(f, bufSz)
	zero := make([]byte, pageSize)
	if _, err := bw.Write(zero); err != nil {
		f.Close()
		return nil, err
	}
	return &sqlWriter{f: f, bw: bw, pageSize: pageSize, nextPageNo: 2, overflow: make([]byte, pageSize)}, nil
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
	chunk := w.pageSize - 4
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

func (w *sqlWriter) localPayloadLen(pLen int, isTableLeaf bool) int {
	u := w.pageSize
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
	pgSz := w.pageSize
	page := make([]byte, pgSz)
	ptrs := make([]uint16, pgSz/2)
	numCells := 0
	contentStart := pgSz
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
		pgno, err := w.writePage(page)
		if err != nil {
			return err
		}
		leaves = append(leaves, tableLeafEntry{pgno: pgno, maxRowid: lastRowid})
		clear(page)
		numCells = 0
		contentStart = pgSz
		return nil
	}

	for {
		rowid, payload, ok := next()
		if !ok {
			break
		}
		loc := w.localPayloadLen(len(payload), true)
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
		clear(page)
		numCells = 0
		contentStart = pgSz
		var cell [13]byte

		flushInt := func(rightChild tableLeafEntry) error {
			page[0] = 0x05
			binary.BigEndian.PutUint16(page[3:5], uint16(numCells))
			binary.BigEndian.PutUint16(page[5:7], uint16(contentStart))
			binary.BigEndian.PutUint32(page[8:12], rightChild.pgno)
			for i := 0; i < numCells; i++ {
				binary.BigEndian.PutUint16(page[12+i*2:14+i*2], ptrs[i])
			}
			pgno, err := w.writePage(page)
			if err != nil {
				return err
			}
			nextLevel = append(nextLevel, tableLeafEntry{pgno: pgno, maxRowid: rightChild.maxRowid})
			clear(page)
			numCells = 0
			contentStart = pgSz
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
	pgSz := w.pageSize
	page := make([]byte, pgSz)
	ptrs := make([]uint16, pgSz/2)
	var cellHdr [9]byte
	if count == 0 {
		page[0] = 0x0a
		binary.BigEndian.PutUint16(page[5:7], uint16(pgSz))
		root, err := w.writePage(page)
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
		loc := w.localPayloadLen(pLen, false)
		var tmp [9]byte
		cellLen := putSQLVarint(tmp[:], uint64(pLen)) + loc
		if loc < pLen {
			cellLen += 4
		}
		if i > curStart && used+2+cellLen > pgSz {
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
		clear(page)
		numCells := 0
		contentStart := pgSz
		for i := lf.start; i < lf.end; i++ {
			payload := getPayload(i)
			loc := w.localPayloadLen(len(payload), false)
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
		pgno, err := w.writePage(page)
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
			loc := w.localPayloadLen(pLen, false)
			var tmp [9]byte
			cellLen := 4 + putSQLVarint(tmp[:], uint64(pLen)) + loc
			if loc < pLen {
				cellLen += 4
			}
			if i > cur && used+2+cellLen > pgSz {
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
			clear(page)
			numCells := 0
			contentStart := pgSz
			for i := sp.start; i < sp.end; i++ {
				payload := sepKeys[i]
				loc := w.localPayloadLen(len(payload), false)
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
			pgno, err := w.writePage(page)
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
	pgSz := w.pageSize
	p1 := make([]byte, pgSz)
	copy(p1[0:16], "SQLite format 3\x00")
	binary.BigEndian.PutUint16(p1[16:18], uint16(pgSz))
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
	contentStart := pgSz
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
	if _, err := w.f.WriteAt(p1, 0); err != nil {
		w.f.Close()
		return err
	}
	return w.f.Close()
}

var (
	changesReadMu  sync.Mutex
	changesReadBuf []byte
)

// ReadChangesTable streams `SELECT data FROM changes ORDER BY seq` directly from a SQLite 3 file.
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
	var mem []byte
	sz := fi.Size()
	if sz >= 100 && sz <= 16<<20 {
		changesReadMu.Lock()
		buf := changesReadBuf
		changesReadBuf = nil
		changesReadMu.Unlock()
		if cap(buf) < int(sz) {
			buf = make([]byte, int(sz))
		} else {
			buf = buf[:int(sz)]
		}
		if _, err := io.ReadFull(f, buf); err != nil {
			return err
		}
		mem = buf
		defer func() {
			if cap(buf) <= 8<<20 {
				changesReadMu.Lock()
				if cap(changesReadBuf) < cap(buf) {
					changesReadBuf = buf[:0]
				}
				changesReadMu.Unlock()
			}
		}()
	}
	var hdr [100]byte
	if mem != nil {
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
