//go:build !linux

package main

import (
	"os"
	"testing"
)

// openPTY: liveness reads /proc, so its tests are Linux's.
func openPTY(t *testing.T) *os.File {
	t.Skip("no /proc here")
	return nil
}
