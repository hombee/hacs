package main

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/gorilla/websocket"
)

func TestCloudRejectsUncorrelatedMediaReply(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		conn, err := (&websocket.Upgrader{}).Upgrade(w, r, nil)
		if err != nil {
			t.Error(err)
			return
		}
		defer conn.Close()
		var frame mediaRequest
		if err = conn.ReadJSON(&frame); err != nil {
			t.Error(err)
			return
		}
		_ = conn.WriteJSON(mediaReply{ID: "unrelated", Status: 200, Body: &signal{Ticket: "unexpected"}})
	}))
	defer server.Close()
	c := cloud{"ws" + strings.TrimPrefix(server.URL, "http"), "secret"}
	ctx, cancel := context.WithTimeout(t.Context(), 2*time.Second)
	defer cancel()
	if result, err := c.call(ctx, signal{Action: "publish"}); err == nil || result.Ticket != "" {
		t.Fatal("accepted a response from a different request")
	}
}
