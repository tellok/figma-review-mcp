package main

import (
	"os"
	"sync"
	"syscall"
)

type fileKey struct {
	dev uint64
	ino uint64
	sz  int64
	mt  int64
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

const (
	maxCachedBases      = 2
	maxCachedDeltas     = 8
	maxCachedBaseBytes  = 24 << 20
	maxCachedDeltaBytes = 8 << 20
)

type idxCacheEntry struct {
	key   fileKey
	idx   *BinaryIndex
	bytes int64
}

type dltCacheEntry struct {
	key   fileKey
	dlt   *DeltaIndex
	bytes int64
}

type indexCache struct {
	mu         sync.Mutex
	bases      []idxCacheEntry
	baseBytes  int64
	deltas     []dltCacheEntry
	deltaBytes int64
}

var globalCache indexCache

func (c *indexCache) PutBase(path string, idx *BinaryIndex) {
	k, ok := statKey(path)
	if !ok {
		return
	}
	est := idx.ApproxBytes()
	if est > maxCachedBaseBytes {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	for i := range c.bases {
		if c.bases[i].key == k {
			c.baseBytes -= c.bases[i].bytes
			c.bases[i] = idxCacheEntry{key: k, idx: idx, bytes: est}
			c.baseBytes += est
			return
		}
	}
	c.bases = append(c.bases, idxCacheEntry{key: k, idx: idx, bytes: est})
	c.baseBytes += est
	for len(c.bases) > maxCachedBases || (c.baseBytes > maxCachedBaseBytes && len(c.bases) > 1) {
		c.baseBytes -= c.bases[0].bytes
		c.bases[0].idx = nil
		copy(c.bases, c.bases[1:])
		c.bases = c.bases[:len(c.bases)-1]
	}
}

func (c *indexCache) GetBase(path string) (*BinaryIndex, error) {
	k, ok := statKey(path)
	if ok {
		c.mu.Lock()
		for i := range c.bases {
			if c.bases[i].key == k {
				e := c.bases[i]
				if i < len(c.bases)-1 {
					copy(c.bases[i:], c.bases[i+1:])
					c.bases[len(c.bases)-1] = e
				}
				c.mu.Unlock()
				return e.idx, nil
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
	est := dlt.ApproxBytes()
	if est > maxCachedDeltaBytes {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	for i := range c.deltas {
		if c.deltas[i].key == k {
			c.deltaBytes -= c.deltas[i].bytes
			c.deltas[i] = dltCacheEntry{key: k, dlt: dlt, bytes: est}
			c.deltaBytes += est
			return
		}
	}
	c.deltas = append(c.deltas, dltCacheEntry{key: k, dlt: dlt, bytes: est})
	c.deltaBytes += est
	for len(c.deltas) > maxCachedDeltas || (c.deltaBytes > maxCachedDeltaBytes && len(c.deltas) > 1) {
		c.deltaBytes -= c.deltas[0].bytes
		c.deltas[0].dlt = nil
		copy(c.deltas, c.deltas[1:])
		c.deltas = c.deltas[:len(c.deltas)-1]
	}
}

func (c *indexCache) GetDelta(path string) (*DeltaIndex, error) {
	k, ok := statKey(path)
	if ok {
		c.mu.Lock()
		for i := range c.deltas {
			if c.deltas[i].key == k {
				e := c.deltas[i]
				if i < len(c.deltas)-1 {
					copy(c.deltas[i:], c.deltas[i+1:])
					c.deltas[len(c.deltas)-1] = e
				}
				c.mu.Unlock()
				return e.dlt, nil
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
