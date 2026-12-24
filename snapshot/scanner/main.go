// Stream a single Figma document to the SQLite writer. No full node tree is retained.
package main

import (
	"bufio"
	"bytes"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"encoding/json/jsontext"
	"errors"
	"fmt"
	"io"
	"os"
)

func readString(raw []byte, dst *string) error {
	if len(raw) >= 2 && raw[0] == '"' && !bytes.ContainsRune(raw, '\\') {
		*dst = string(raw[1 : len(raw)-1])
		return nil
	}
	return json.Unmarshal(raw, dst)
}

type scanner struct {
	d       *jsontext.Decoder
	out     *json.Encoder
	count   int
	buffers [513][]byte
}

func (s *scanner) expect(kind jsontext.Kind) error {
	t, err := s.d.ReadToken()
	if err != nil {
		return err
	}
	if t.Kind() != kind {
		return fmt.Errorf("unexpected token at offset %d", s.d.InputOffset())
	}
	return nil
}

func (s *scanner) text() (string, error) {
	t, err := s.d.ReadToken()
	if err != nil {
		return "", err
	}
	if t.Kind() != '"' {
		return "", errors.New("expected string")
	}
	return t.String(), nil
}

// Record the two byte ranges surrounding the children array. A parent digest
// includes ordered child IDs, never their nested properties. Length-prefix
// decoded keys and terminate raw JSON values with NUL (invalid in raw JSON).
func (s *scanner) node(parent, depth int) (string, error) {
	if depth > 512 {
		return "", errors.New("tree too deep")
	}
	if err := s.expect('{'); err != nil {
		return "", err
	}
	start := s.d.InputOffset() - 1
	s.count++
	pos := s.count
	var left, right int64
	var id, name, kind string
	var children []string
	h := sha256.New()
	sep := []byte{0}
	var length [8]byte
	buf := s.buffers[depth][:0]
	for s.d.PeekKind() != '}' {
		k, err := s.text()
		if err != nil {
			return "", err
		}
		binary.LittleEndian.PutUint64(length[:], uint64(len(k)))
		buf = append(buf, length[:]...)
		buf = append(buf, k...)
		if k == "children" {
			if err = s.expect('['); err != nil {
				return "", err
			}
			left = s.d.InputOffset()
			children = []string{}
			for s.d.PeekKind() != ']' {
				child, err := s.node(pos, depth+1)
				if err != nil {
					return "", err
				}
				children = append(children, child)
			}
			if err = s.expect(']'); err != nil {
				return "", err
			}
			right = s.d.InputOffset() - 1
			ids, _ := json.Marshal(children)
			buf = append(buf, ids...)
		} else {
			value, err := s.d.ReadValue()
			if err != nil {
				return "", err
			}
			if len(value) > 4096 {
				h.Write(buf)
				buf = buf[:0]
				h.Write(value)
			} else {
				buf = append(buf, value...)
			}
			switch k {
			case "id":
				err = readString(value, &id)
			case "name":
				err = readString(value, &name)
			case "type":
				err = readString(value, &kind)
			}
			if err != nil {
				return "", err
			}
		}
		buf = append(buf, sep...)
		if len(buf) > 4096 {
			h.Write(buf)
			buf = buf[:0]
		}
	}
	if err := s.expect('}'); err != nil {
		return "", err
	}
	if id == "" || kind == "" || (parent == 0 && kind != "DOCUMENT") {
		return "", errors.New("invalid node")
	}
	end := s.d.InputOffset()
	if left == 0 {
		left = end
		right = end
	}
	h.Write(buf)
	s.buffers[depth] = buf[:0]
	err := s.out.Encode([]any{pos, s.count, id, parent, name, kind, hex.EncodeToString(h.Sum(nil)), start, left, right, end, children})
	return id, err
}

func scan(in io.Reader, out io.Writer) error {
	s := scanner{d: jsontext.NewDecoder(in), out: json.NewEncoder(out)}
	if err := s.expect('{'); err != nil {
		return err
	}
	meta := map[string]string{}
	for s.d.PeekKind() != '}' {
		k, err := s.text()
		if err != nil {
			return err
		}
		switch k {
		case "document":
			if s.count != 0 {
				return errors.New("duplicate document")
			}
			_, err = s.node(0, 0)
		case "version", "lastModified":
			meta[k], err = s.text()
		default:
			err = s.d.SkipValue()
		}
		if err != nil {
			return err
		}
	}
	if err := s.expect('}'); err != nil {
		return err
	}
	if _, err := s.d.ReadToken(); err != io.EOF || s.count == 0 {
		return errors.New("incomplete or trailing input")
	}
	return s.out.Encode(meta)
}

func main() {
	out := bufio.NewWriterSize(os.Stdout, 128<<10)
	if err := scan(os.Stdin, out); err != nil || out.Flush() != nil {
		os.Exit(1)
	}
}
