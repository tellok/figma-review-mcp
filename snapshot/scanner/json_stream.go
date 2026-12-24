package main

import (
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"syscall"
	"unicode/utf16"
	"unicode/utf8"
)

type mmapFile struct {
	f    *os.File
	data []byte
}

const (
	maxMmapBytes  = 128 << 20
	mmapEvictStep = 8 << 20
)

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
	if sz == 0 || sz > maxMmapBytes {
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
		_ = syscall.Madvise(m.data, syscall.MADV_DONTNEED)
		_ = syscall.Munmap(m.data)
		m.data = nil
	}
	if m.f != nil {
		_ = m.f.Close()
		m.f = nil
	}
}

type jsonStream struct {
	r       io.Reader
	file    *os.File
	buf     []byte
	pos     int
	end     int
	baseOff int64
	eof     bool
	// Optional periodic page eviction for large read-only file-backed mmaps.
	evictMmap bool
	evictPos  int
	// Raw range flushing hooks during scanRawValue or streaming number hashing
	rawMark int // -1 if not capturing raw slice
	rawH    *nodeHasher
	rawW    *wy128
	rawCap  *[]byte
	// Reusable scratch buffers to prevent stack-escape heap allocations in recursive calls.
	decKeyBuf []byte
	numBuf    []byte
}

func newJSONStream(r io.Reader, f *os.File) *jsonStream {
	return &jsonStream{
		r:         r,
		file:      f,
		buf:       make([]byte, 512<<10),
		rawMark:   -1,
		decKeyBuf: make([]byte, 0, 64),
		numBuf:    make([]byte, 0, 64),
	}
}

func newJSONSliceStream(data []byte, baseOff int64) *jsonStream {
	return &jsonStream{
		buf:       data,
		pos:       0,
		end:       len(data),
		baseOff:   baseOff,
		eof:       true,
		rawMark:   -1,
		decKeyBuf: make([]byte, 0, 64),
		numBuf:    make([]byte, 0, 64),
	}
}

// maybeEvictMmap releases already-scanned read-only mmap pages back to the OS
// every mmapEvictStep bytes so scanning large formatted files stays within strict memory limits.
func (j *jsonStream) maybeEvictMmap() {
	if !j.evictMmap || j.pos-j.evictPos < mmapEvictStep {
		return
	}
	// Keep 4 MiB trailing window hot for active parent frames; align down to 4 KiB page boundary.
	upto := (j.pos - (4 << 20)) &^ 4095
	if upto > j.evictPos {
		_ = syscall.Madvise(j.buf[j.evictPos:upto], syscall.MADV_DONTNEED)
		j.evictPos = upto
	}
}

func (j *jsonStream) absOff() int64 { return j.baseOff + int64(j.pos) }

func (j *jsonStream) flushRaw(upto int) {
	if j.rawMark >= 0 && upto > j.rawMark {
		chunk := j.buf[j.rawMark:upto]
		if j.rawH != nil {
			j.rawH.Write(chunk)
		}
		if j.rawW != nil {
			j.rawW.Write(chunk)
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

const eightSpaces uint64 = 0x2020202020202020

func (j *jsonStream) skipWS() error {
	for {
		p := j.pos
		e := j.end
		b := j.buf
		for p < e {
			c := b[p]
			if c > ' ' {
				j.pos = p
				return nil
			}
			if c == ' ' {
				for p+8 <= e && binary.LittleEndian.Uint64(b[p:]) == eightSpaces {
					p += 8
				}
				for p < e && b[p] == ' ' {
					p++
				}
				continue
			}
			if c != '\n' && c != '\r' && c != '\t' {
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

// readStringSlice returns a zero-copy slice into j.buf when mmap-backed (j.eof)
// and the string is unescaped ASCII; otherwise decodes into dst.
// The bool return indicates whether the slice is borrowed from j.buf (safe for InsertSlice).
func (j *jsonStream) readStringSlice(dst []byte) ([]byte, bool, error) {
	if j.pos >= j.end || j.buf[j.pos] <= ' ' {
		if err := j.skipWS(); err != nil {
			return nil, false, err
		}
	}
	if j.buf[j.pos] != '"' {
		return nil, false, fmt.Errorf("expected string at %d", j.absOff())
	}
	if j.eof {
		b := j.buf
		p := j.pos + 1
		e := j.end
		start := p
		for p < e && safeStrChar[b[p]] {
			p++
		}
		if p < e && b[p] == '"' {
			j.pos = p + 1
			return b[start:p], true, nil
		}
	}
	dec, err := j.readStringDecoded(dst)
	return dec, false, err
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
	// Fast path: unescaped ASCII string inside buffer
	b := j.buf
	p := j.pos
	e := j.end
	start := p
	for p < e && safeStrChar[b[p]] {
		p++
	}
	if p < e && b[p] == '"' {
		dst = append(dst[:0], b[start:p]...)
		j.pos = p + 1
		return dst, nil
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

// scanRawValue validates a complete JSON value and hashes its exact raw bytes
// (used for legacy --sha256 mode and skipping unhashed top-level metadata).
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

const (
	tagStr0  uint64 = 0x517cc1b727220a95
	tagStr1  uint64 = 0x9e3779b97f4a7c15
	tagNum0  uint64 = 0x2545f4914f6cdd1d
	tagNum1  uint64 = 0x94d049bb133111eb
	tagObj0  uint64 = 0xd6e8feb86659fd93
	tagObj1  uint64 = 0xa5a3564e27f8862d
	tagArr0  uint64 = 0x9fb21c651e98df25
	tagArr1  uint64 = 0xbf58476d1ce4e5b9
	litTrue0 uint64 = 0x3c79ac492ba7b653
	litTrue1 uint64 = 0x1c69b3f74ac4ae35
	litFls0  uint64 = 0x7a8b9c0d1e2f3a4b
	litFls1  uint64 = 0x5c6d7e8f9a0b1c2d
	litNull0 uint64 = 0xe1f2a3b4c5d6e7f8
	litNull1 uint64 = 0x8f7e6d5c4b3a2918
)

// hashNormalizedValue validates a JSON value and returns a whitespace-independent,
// object-key-order-independent 128-bit digest directly without intermediate wy128 buffers,
// preserving exact in-string bytes (including spaces) and array element ordering.
func (j *jsonStream) hashNormalizedValue(dupStack []dupSet, depth int, tmpBuf *[]byte) (uint64, uint64, error) {
	if j.pos < j.end && j.buf[j.pos] == ' ' {
		j.pos++
	}
	if j.pos >= j.end || j.buf[j.pos] <= ' ' {
		if err := j.skipWS(); err != nil {
			return 0, 0, err
		}
	}
	c := j.buf[j.pos]
	switch c {
	case '"':
		b := j.buf
		p := j.pos + 1
		e := j.end
		start := p
		for p < e && safeStrChar[b[p]] {
			p++
		}
		if p < e && b[p] == '"' {
			h0, h1 := wyHash128Bytes(b[start:p])
			j.pos = p + 1
			return h0 ^ tagStr0, h1 ^ tagStr1, nil
		}
		dec, err := j.readStringDecoded((*tmpBuf)[:0])
		if err != nil {
			return 0, 0, err
		}
		*tmpBuf = dec
		h0, h1 := wyHash128Bytes(dec)
		return h0 ^ tagStr0, h1 ^ tagStr1, nil

	case '{':
		if depth >= len(dupStack) {
			return 0, 0, errors.New("nested value too deep")
		}
		j.pos++
		if j.pos >= j.end || j.buf[j.pos] <= ' ' {
			if err := j.skipWS(); err != nil {
				return 0, 0, err
			}
		}
		if j.buf[j.pos] == '}' {
			j.pos++
			return tagObj0, tagObj1, nil
		}
		ds := &dupStack[depth]
		ds.Reset()
		var acc0, acc1, count uint64
		for {
			if j.buf[j.pos] != '"' {
				return 0, 0, errors.New("expected key")
			}
			kStart := j.pos + 1
			p := kStart
			e := j.end
			b := j.buf
			for p < e && safeStrChar[b[p]] {
				p++
			}
			var k0, k1 uint64
			if p < e && b[p] == '"' {
				keyBytes := b[kStart:p]
				k0, k1 = wyHash128Bytes(keyBytes)
				if j.eof {
					if !ds.InsertSliceHashed(keyBytes, k0) {
						return 0, 0, errors.New("duplicate key")
					}
				} else if !ds.InsertBytesHashed(keyBytes, k0) {
					return 0, 0, errors.New("duplicate key")
				}
				j.pos = p + 1
			} else {
				kb, err := j.readStringDecoded(j.decKeyBuf[:0])
				if err != nil {
					return 0, 0, err
				}
				j.decKeyBuf = kb
				k0, k1 = wyHash128Bytes(kb)
				if j.eof {
					cp := append([]byte(nil), kb...)
					if !ds.InsertSliceHashed(cp, k0) {
						return 0, 0, errors.New("duplicate key")
					}
				} else if !ds.InsertBytesHashed(kb, k0) {
					return 0, 0, errors.New("duplicate key")
				}
			}
			if j.pos >= j.end || j.buf[j.pos] != ':' {
				if err := j.expectByte(':'); err != nil {
					return 0, 0, err
				}
			} else {
				j.pos++
			}
			v0, v1, err := j.hashNormalizedValue(dupStack, depth+1, tmpBuf)
			if err != nil {
				return 0, 0, err
			}
			acc0 += wymix(k0^v0^wyp0, k1^v1^wyp1)
			acc1 ^= wymix(k1^v0^wyp2, k0^v1^wyp3)
			count++

			if j.pos >= j.end || j.buf[j.pos] <= ' ' {
				if err := j.skipWS(); err != nil {
					return 0, 0, err
				}
			}
			nc := j.buf[j.pos]
			if nc == ',' {
				j.pos++
				if j.pos < j.end && j.buf[j.pos] == ' ' {
					j.pos++
				}
				if j.pos >= j.end || j.buf[j.pos] <= ' ' {
					if err := j.skipWS(); err != nil {
						return 0, 0, err
					}
				}
				continue
			}
			if nc == '}' {
				j.pos++
				h0 := wymix(acc0^tagObj0, acc1^count^wyp1)
				h1 := wymix(acc1^tagObj1, acc0^(count*wyp3))
				return h0, h1, nil
			}
			return 0, 0, errors.New("expected , or }")
		}

	case '[':
		j.pos++
		if j.pos >= j.end || j.buf[j.pos] <= ' ' {
			if err := j.skipWS(); err != nil {
				return 0, 0, err
			}
		}
		if j.buf[j.pos] == ']' {
			j.pos++
			return tagArr0, tagArr1, nil
		}
		s0, s1 := tagArr0, tagArr1
		var count uint64
		for {
			v0, v1, err := j.hashNormalizedValue(dupStack, depth+1, tmpBuf)
			if err != nil {
				return 0, 0, err
			}
			s0 = wymix(s0^v0^wyp1, s1^count^wyp2)
			s1 = wymix(s1^v1^wyp3, s0^wyp0)
			count++
			if j.pos >= j.end || j.buf[j.pos] <= ' ' {
				if err := j.skipWS(); err != nil {
					return 0, 0, err
				}
			}
			nc := j.buf[j.pos]
			if nc == ',' {
				j.pos++
				continue
			}
			if nc == ']' {
				j.pos++
				return wymix(s0^wyp0, count^tagArr0), wymix(s1^wyp2, count^tagArr1), nil
			}
			return 0, 0, errors.New("expected , or ]")
		}

	case 't':
		if err := j.skipLitFast("true"); err != nil {
			return 0, 0, err
		}
		return litTrue0, litTrue1, nil

	case 'f':
		if err := j.skipLitFast("false"); err != nil {
			return 0, 0, err
		}
		return litFls0, litFls1, nil

	case 'n':
		if err := j.skipLitFast("null"); err != nil {
			return 0, 0, err
		}
		return litNull0, litNull1, nil

	default:
		if c == '-' || (c >= '0' && c <= '9') {
			if j.eof || j.end-j.pos >= 64 {
				start := j.pos
				if err := j.skipNumberFast(); err != nil {
					return 0, 0, err
				}
				h0, h1 := wyHash128Bytes(j.buf[start:j.pos])
				return h0 ^ tagNum0, h1 ^ tagNum1, nil
			}
			j.numBuf = j.numBuf[:0]
			j.rawCap = &j.numBuf
			j.rawMark = j.pos
			err := j.skipNumberFast()
			if err == nil {
				j.flushRaw(j.pos)
			}
			j.rawMark = -1
			j.rawCap = nil
			if err != nil {
				return 0, 0, err
			}
			h0, h1 := wyHash128Bytes(j.numBuf)
			return h0 ^ tagNum0, h1 ^ tagNum1, nil
		}
		return 0, 0, fmt.Errorf("unexpected char %q at %d", c, j.absOff())
	}
}

// extractRawObject extracts a balanced `{...}` object (zero-copy subslice when mmap-backed).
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
	if zeroCopy {
		b := j.buf
		p := j.pos + 1
		e := j.end
		depth := 1
		for p < e {
			for p < e && !braceOrQuote[b[p]] {
				p++
			}
			if p >= e {
				break
			}
			c := b[p]
			if c == '"' {
				p++
				for p < e {
					for p < e && safeStrChar[b[p]] {
						p++
					}
					if p >= e {
						break
					}
					sc := b[p]
					if sc == '"' {
						p++
						break
					}
					if sc == '\\' {
						p += 2
						continue
					}
					p++
				}
				continue
			}
			if c == '{' {
				depth++
				p++
				continue
			}
			depth--
			p++
			if depth == 0 {
				j.pos = p
				return b[startPos:p], startOff, nil
			}
		}
		return nil, 0, errors.New("unterminated object")
	}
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
			if inStr {
				if esc {
					esc = false
					p++
					continue
				}
				for p < e {
					for p < e && safeStrChar[b[p]] {
						p++
					}
					if p >= e {
						break
					}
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
			for p < e && !braceOrQuote[b[p]] {
				p++
			}
			if p >= e {
				break
			}
			switch b[p] {
			case '"':
				inStr = true
			case '{':
				depth++
			case '}':
				depth--
				if depth == 0 {
					p++
					j.pos = p
					out = append(out, b[segStart:p]...)
					return out, startOff, nil
				}
			}
			p++
		}
		out = append(out, b[segStart:p]...)
		j.pos = p
		if err := j.fill(); err != nil {
			return nil, 0, errors.New("unterminated object")
		}
	}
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

func appendJSONStringBytes(dst []byte, s []byte) []byte {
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

func parseRawString(raw []byte, dst *string) error {
	if len(raw) >= 2 && raw[0] == '"' && raw[len(raw)-1] == '"' {
		hasEsc := false
		for i := 1; i < len(raw)-1; i++ {
			if raw[i] == '\\' {
				hasEsc = true
				break
			}
		}
		if !hasEsc {
			*dst = string(raw[1 : len(raw)-1])
			return nil
		}
	}
	return json.Unmarshal(raw, dst)
}
