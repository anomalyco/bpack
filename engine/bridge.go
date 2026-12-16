// Linux build operations linked statically into the Blood executable.
package main

import "C"

import (
	"encoding/json"
	"fmt"
	"os"
)

type step struct {
	Op, Body string
	Line     int
}
type plan struct {
	Context, File, Tag, Arch, Store, Output, Target string
	Args                                            []string
	Pull, NoCache, Offline                          bool
	Steps                                           []step
}

//export bpack_execute
func bpack_execute(request *C.char) C.int {
	var p plan
	if err := json.Unmarshal([]byte(C.GoString(request)), &p); err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	if err := build(p); err != nil {
		fmt.Fprintln(os.Stderr, err)
		return 1
	}
	return 0
}

//export bpack_stage
func bpack_stage() C.int {
	if err := enterStage(); err != nil {
		fmt.Fprintln(os.Stderr, "RUN:", err)
		return 1
	}
	return 0
}

func main() {}
