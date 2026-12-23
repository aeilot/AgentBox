package agentbox

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"time"
	"unicode/utf8"
)

type RunOptions struct {
	Stdin          []byte
	CWD            string
	Env            map[string]string
	TimeoutSeconds uint32
	RequestID      string
}

type Completed struct {
	ExecutionID    string
	Code           int32
	Stdout, Stderr []byte
}

func (s *stream) send(data []byte) {
	enc := json.NewEncoder(s.Conn)
	for len(data) > 0 {
		n := min(len(data), maxChunk)
		if enc.Encode(fields{"op": "stdin", "data": data[:n]}) != nil {
			s.finishWrite()
			return
		}
		data = data[n:]
	}
	if enc.Encode(fields{"op": "eof"}) != nil {
		s.finishWrite()
	}
}

// A command may exit without reading stdin. Give a terminal frame already
// in flight precedence over a concurrent broken pipe.
func (s *stream) finishWrite() {
	s.SetReadDeadline(time.Now().Add(time.Second))
}

func (s *stream) collect(ctx context.Context, input []byte, result *Completed) error {
	done := make(chan struct{})
	go func() {
		defer close(done)
		s.send(input)
	}()
	// Join the writer before giving the caller ownership of the input back.
	defer func() { s.close(); <-done }()
	for {
		var msg struct {
			Event string
			Data  *string
			Code  *int32
			Error *Error
		}
		if err := s.read(ctx, &msg); err != nil {
			return err
		}
		switch msg.Event {
		case "exit":
			if msg.Code == nil {
				return unknown(ctx)
			}
			result.Code = *msg.Code
			return nil
		case "failed":
			if msg.Error == nil || msg.Error.Code == "" {
				return unknown(ctx)
			}
			return msg.Error
		case "stdout", "stderr":
			if msg.Data == nil {
				return unknown(ctx)
			}
			data, err := base64.StdEncoding.Strict().DecodeString(*msg.Data)
			if err != nil || base64.StdEncoding.EncodedLen(len(data)) != len(*msg.Data) {
				return unknown(ctx)
			}
			if len(data) > maxChunk || len(result.Stdout)+len(result.Stderr)+len(data) > maxOutput {
				return &Error{Code: "OutputLimit", Message: "command output too large"}
			}
			if msg.Event == "stdout" {
				result.Stdout = append(result.Stdout, data...)
			} else {
				result.Stderr = append(result.Stderr, data...)
			}
		default:
			return unknown(ctx)
		}
	}
}

// Run executes argv once and buffers at most 64 MiB of combined output.
// Nonzero exit is a result. After an interruption the returned bytes may be
// partial and the caller must reconcile the outcome before retrying.
func (a *Agent) Run(ctx context.Context, argv []string, o RunOptions) (Completed, error) {
	var result Completed
	for _, v := range argv {
		if !utf8.ValidString(v) {
			return result, &Error{Code: "InvalidInput", Message: "invalid UTF-8 in argv"}
		}
	}
	cmd := fields{"op": "exec", "agent": a.ID, "group": a.group.ID, "argv": argv, "timeout_s": fallback(o.TimeoutSeconds, 60)}
	c := a.group.client
	if o.CWD != "" || len(o.Env) > 0 {
		extra := fields{}
		if o.CWD != "" {
			if !utf8.ValidString(o.CWD) {
				return result, &Error{Code: "InvalidInput", Message: "invalid UTF-8 in cwd"}
			}
			extra["cwd"] = o.CWD
		}
		if len(o.Env) > 0 {
			for k, v := range o.Env {
				if !utf8.ValidString(k) || !utf8.ValidString(v) {
					return result, &Error{Code: "InvalidInput", Message: "invalid UTF-8 in environment"}
				}
			}
			extra["env"] = o.Env
		}
		if err := c.require(ctx, "exec_context"); err != nil {
			return result, err
		}
		cmd["context"] = extra
	}
	var ack struct{ Execution string }
	s, err := c.begin(ctx, cmd, o.RequestID, &ack)
	if err != nil {
		return result, err
	}
	if ack.Execution == "" {
		s.close()
		return result, unknown(ctx)
	}
	result.ExecutionID = ack.Execution
	err = s.collect(ctx, o.Stdin, &result)
	return result, err
}
