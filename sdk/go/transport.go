// Package agentbox is a Unix socket client for AgentBox. Client and Group can
// be shared by concurrent callers. Each operation has its own connection.
package agentbox

import (
	"bufio"
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net"
	"os"
	"strings"
	"time"
	"unicode/utf8"
)

const (
	maxFrame  = 256 << 10
	maxChunk  = 16 << 10
	maxOutput = 64 << 20
)

// Error carries a stable daemon or SDK code. A caller can use errors.Is
// for context cancellation as well as errors.As for the outcome code.
type Error struct {
	Code    string `json:"code"`
	Message string `json:"message"`
	cause   error
}

func (e *Error) Error() string { return e.Code + ": " + e.Message }
func (e *Error) Unwrap() error { return e.cause }
func unknown(ctx context.Context) *Error {
	return &Error{"OutcomeUnknown", "response unavailable, reconcile before retrying", ctx.Err()}
}

type Client struct {
	socket string
	token  string
}

// Format never includes the bearer token.
func (c Client) Format(f fmt.State, verb rune) { fmt.Fprintf(f, "agentbox.Client(%q)", c.socket) }

func New(socket, token string) (*Client, error) {
	if socket == "" || token == "" || !utf8.ValidString(token) {
		return nil, &Error{Code: "InvalidInput", Message: "socket and token required"}
	}
	return &Client{socket, token}, nil
}

// FromEnv reads AGENTBOX_SOCKET and AGENTBOX_TOKEN_FILE.
func FromEnv() (*Client, error) {
	key, err := os.ReadFile(os.Getenv("AGENTBOX_TOKEN_FILE"))
	if err != nil {
		return nil, err
	}
	return New(os.Getenv("AGENTBOX_SOCKET"), strings.TrimSpace(string(key)))
}

type fields map[string]any
type stream struct {
	net.Conn
	reader *bufio.Reader
	stop   func() bool
}

func (s *stream) close() {
	s.stop()
	s.Close()
}

func (s *stream) read(ctx context.Context, out any) error {
	frame, err := s.reader.ReadSlice('\n')
	if err != nil || len(frame) > maxFrame+1 || !utf8.Valid(frame) ||
		json.Unmarshal(frame, out) != nil {
		return unknown(ctx)
	}
	return nil
}

func (s *stream) response(ctx context.Context, out any) error {
	var reply map[string]json.RawMessage
	if s.read(ctx, &reply) != nil || len(reply) != 1 {
		return unknown(ctx)
	}
	if data, ok := reply["error"]; ok {
		var e Error
		if json.Unmarshal(data, &e) != nil || e.Code == "" {
			return unknown(ctx)
		}
		return &e
	}
	if data := bytes.TrimSpace(reply["ok"]); len(data) == 0 || data[0] != '{' || json.Unmarshal(data, out) != nil {
		return unknown(ctx)
	}
	return nil
}

func (c *Client) begin(ctx context.Context, cmd fields, id string, out any) (*stream, error) {
	if id == "" {
		var key [16]byte
		if _, err := rand.Read(key[:]); err != nil {
			return nil, err
		}
		id = hex.EncodeToString(key[:])
	}
	data, err := json.Marshal(fields{"v": 1, "id": id, "token": c.token, "command": cmd})
	if err != nil || len(data) > maxFrame {
		return nil, &Error{Code: "InvalidInput", Message: "invalid or oversized request"}
	}
	dial := net.Dialer{Timeout: 5 * time.Second}
	conn, err := dial.DialContext(ctx, "unix", c.socket)
	if err != nil {
		return nil, &Error{"Unavailable", "cannot connect to agentboxd", err}
	}
	s := &stream{conn, bufio.NewReaderSize(conn, maxFrame+1), context.AfterFunc(ctx, func() { conn.Close() })}
	seconds, _ := cmd["timeout_s"].(uint32)
	limit := max(30, 10+int64(seconds))
	if limit > 3610 {
		s.close()
		return nil, &Error{Code: "InvalidInput", Message: "timeout exceeds 3600 seconds"}
	}
	err = conn.SetDeadline(time.Now().Add(time.Duration(limit) * time.Second))
	if err == nil {
		_, err = conn.Write(append(data, '\n'))
	}
	if err != nil {
		s.close()
		return nil, unknown(ctx)
	}
	if err = s.response(ctx, out); err != nil {
		s.close()
		return nil, err
	}
	return s, nil
}

func (c *Client) call(ctx context.Context, cmd fields, id string, out any) error {
	s, err := c.begin(ctx, cmd, id, out)
	if err == nil {
		s.close()
	}
	return err
}

func (c *Client) require(ctx context.Context, capability string) error {
	var info struct{ Capabilities map[string]json.RawMessage }
	if err := c.call(ctx, fields{"op": "info"}, "", &info); err != nil {
		return err
	}
	if string(info.Capabilities[capability]) != "1" {
		return &Error{Code: "Unsupported", Message: capability + " unavailable"}
	}
	return nil
}
