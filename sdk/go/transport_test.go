package agentbox

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"strings"
	"testing"
	"time"
)

func testStream(t *testing.T, frames string) *stream {
	client, server := net.Pipe()
	t.Cleanup(func() { server.Close(); client.Close() })
	go func() {
		io.WriteString(server, frames)
		server.Close()
	}()
	return &stream{client, bufio.NewReaderSize(client, maxFrame+1), func() bool { return true }}
}

func TestInvalidReply(t *testing.T) {
	for _, body := range []string{"{}", "null", "[]", "{\"ok\":null}", "{\"ok\":{},\"error\":{}}", strings.Repeat(" ", maxFrame) + "{}"} {
		err := testStream(t, body+"\n").response(context.Background(), &Config{})
		var e *Error
		if !errors.As(err, &e) || e.Code != "OutcomeUnknown" {
			t.Fatalf("invalid response accepted (%d bytes)", len(body))
		}
	}
}

func TestEarlyExit(t *testing.T) {
	s := testStream(t, "{\"event\":\"stdout\",\"data\":\"AP8=\"}\n{\"event\":\"exit\",\"code\":19}\n")
	var got Completed
	if err := s.collect(context.Background(), make([]byte, 1<<20), &got); err != nil || got.Code != 19 || string(got.Stdout) != "\x00\xff" {
		t.Fatal(err, got)
	}
}

func TestBrokenStream(t *testing.T) {
	for _, frame := range []string{
		"{\"event\":\"exit\"}\n", "{\"event\":\"stdout\",\"data\":\"AA--\"}\n",
		"{\"event\":\"failed\"}\n", "{\"event\":\"exit\",\"code\":0}",
	} {
		err := testStream(t, frame).collect(context.Background(), nil, &Completed{})
		var e *Error
		if !errors.As(err, &e) || e.Code != "OutcomeUnknown" {
			t.Fatalf("invalid frame %q", frame)
		}
	}
}

func TestCancellation(t *testing.T) {
	c, err := New("/socket", "never-print-this")
	if err != nil || strings.Contains(fmt.Sprintf("%v %+v %#v", c, c, c), c.token) {
		t.Fatal("credential logging")
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	cancel()
	if _, err := c.Groups(ctx); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
}
