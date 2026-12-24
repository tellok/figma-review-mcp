package main

import (
	"bufio"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"os"
	"strconv"
	"strings"
)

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
				case "--base-idx":
					i++
					p.BaseIdx = args[i]
				case "--base-raw":
					i++
					p.BaseRaw = args[i]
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
				case "--a":
					i++
					p.DirA = args[i]
				case "--b":
					i++
					p.DirB = args[i]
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
		switch a {
		case "--bin":
			binMode = true
		case "--sha256":
			useSHA = true
		}
	}
	if err := runStream(binMode, useSHA); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
