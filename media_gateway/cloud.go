package main

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"time"

	rtc "github.com/pion/webrtc/v4"
)

type signal struct {
	Action string `json:"action"`
	SDP    string `json:"sdp,omitempty"`
	Ticket string `json:"ticket,omitempty"`
}

type cloud struct {
	endpoint, token string
}

func (c cloud) call(ctx context.Context, s signal) (signal, error) {
	var result signal
	if c.endpoint == "" || c.token == "" {
		return result, unavailable
	}
	body, err := json.Marshal(s)
	if err != nil {
		return result, err
	}
	req, err := http.NewRequestWithContext(ctx, "POST", c.endpoint, bytes.NewReader(body))
	if err != nil {
		return result, err
	}
	req.Header.Set("Authorization", "Bearer "+c.token)
	req.Header.Set("Content-Type", "application/json")
	res, err := http.DefaultClient.Do(req)
	if err != nil {
		return result, err
	}
	defer res.Body.Close()
	if res.StatusCode != 200 {
		return result, unavailable
	}
	err = json.NewDecoder(io.LimitReader(res.Body, 131072)).Decode(&result)
	return result, err
}

func (c cloud) close(ticket string) {
	if ticket == "" {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), 4*time.Second)
	defer cancel()
	_, _ = c.call(ctx, signal{Action: "close", Ticket: ticket})
}

func (f *feed) publish(ctx context.Context, c cloud) error {
	pc, sdp, err := negotiate(ctx, f.track, "")
	if err != nil {
		return err
	}
	answer, err := c.call(ctx, signal{Action: "publish", SDP: sdp})
	ok := false
	defer func() {
		if !ok {
			pc.Close()
			go c.close(answer.Ticket)
		}
	}()
	if err != nil {
		return err
	}
	connected := make(chan struct{}, 1)
	pc.OnConnectionStateChange(func(state rtc.PeerConnectionState) {
		if state == rtc.PeerConnectionStateConnected {
			select {
			case connected <- struct{}{}:
			default:
			}
		}
	})
	if err = pc.SetRemoteDescription(rtc.SessionDescription{Type: rtc.SDPTypeAnswer, SDP: answer.SDP}); err != nil {
		return err
	}
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-connected:
	}
	f.publisher = pc
	f.ticket = answer.Ticket
	f.cloud = c
	ok = true
	return nil
}
