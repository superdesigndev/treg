//go:build unix

package telemetry

import (
	"os"

	"golang.org/x/sys/unix"
)

// lock takes the sender's lock without waiting; closing the file, or the process exiting, drops it.
func lock(path string) (func(), bool) {
	f, err := os.OpenFile(path, os.O_RDWR|os.O_CREATE, 0o600)
	if err != nil {
		return nil, false
	}
	if unix.Flock(int(f.Fd()), unix.LOCK_EX|unix.LOCK_NB) != nil {
		f.Close()
		return nil, false
	}
	return func() { f.Close() }, true
}
