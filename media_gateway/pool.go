package main

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"fmt"
	"sync"
	"time"

	rtc "github.com/pion/webrtc/v4"
)

func digest(value string) string { return fmt.Sprintf("%x", sha256.Sum256([]byte(value))) }

type feed struct {
	mu                 sync.Mutex
	video              videoStream
	idleUntil          time.Time
	served             bool
	stop               func()
	refs               int
	audio              *sound
	videoPub, audioPub publication
}

type viewer struct {
	remote, listening, subscribed bool
	owner, key                    string
	feed                          *feed
	pc                            *rtc.PeerConnection
	output                        *output
	ticket                        string
	expires                       time.Time
}

type pool struct {
	mu      sync.Mutex
	feeds   map[string]*feed
	viewers map[string]*viewer
	open    func(string, *feed, func()) (func(), error)
}

func newPool() *pool {
	return &pool{feeds: make(map[string]*feed), viewers: make(map[string]*viewer), open: openSource}
}

func (p *pool) acquire(r request) *viewer {
	key := digest(r.Source)
	p.mu.Lock()
	defer p.mu.Unlock()
	f := p.feeds[key]
	if f == nil {
		f = &feed{}
		p.feeds[key] = f
	}
	f.refs++
	f.idleUntil = time.Time{}
	return &viewer{key: key, owner: r.Owner, feed: f}
}

func (p *pool) release(v *viewer) {
	f := v.feed
	f.video.stop(v.output)
	if v.pc != nil {
		v.pc.Close()
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if v.subscribed {
		f.audioPub.release()
	}
	if v.remote {
		go f.videoPub.cloud.close(v.ticket)
		f.videoPub.release()
	}
	if v.listening {
		f.audio.release()
	}
	p.mu.Lock()
	f.refs--
	last := f.refs == 0
	if last && f.served && p.feeds[v.key] == f {
		f.idleUntil = time.Now().Add(10 * time.Second)
		last = false
	}
	if last && p.feeds[v.key] == f {
		delete(p.feeds, v.key)
	}
	p.mu.Unlock()
	if last && f.stop != nil {
		f.stop()
	}
}

func (p *pool) start(ctx context.Context, r request, c cloud) (response, error) {
	v := p.acquire(r)
	ok := false
	defer func() {
		if !ok {
			p.release(v)
		}
	}()
	f := v.feed
	f.mu.Lock()
	if f.stop == nil {
		var err error
		f.stop, err = p.open(r.Source, f, func() {
			p.mu.Lock()
			if p.feeds[v.key] == f {
				delete(p.feeds, v.key)
			}
			p.mu.Unlock()
		})
		if err != nil {
			f.mu.Unlock()
			return response{}, err
		}
	}
	var audio *rtc.TrackLocalStaticRTP
	if r.Audio {
		if f.audio == nil {
			f.mu.Unlock()
			return response{}, stage("audio")
		}
		if err := f.audio.acquire(); err != nil {
			f.mu.Unlock()
			return response{}, stage("audio")
		}
		v.listening = true
		audio = f.audio.track
	}
	sub := signal{Action: "subscribe"}
	if r.Action == "remote" {
		if err := f.videoPub.acquire(ctx, c, &f.video, nil); err != nil {
			f.mu.Unlock()
			return response{}, stage("sfu_publish")
		}
		v.remote = true
		sub.Ticket = f.videoPub.ticket
		if audio != nil {
			if err := f.audioPub.acquire(ctx, c, nil, audio); err != nil {
				f.mu.Unlock()
				return response{}, stage("sfu_audio")
			}
			v.subscribed = true
			sub.AudioTicket = f.audioPub.ticket
		}
	}
	f.mu.Unlock()
	var out response
	var err error
	if r.Action == "remote" {
		result, e := c.call(ctx, sub)
		v.ticket = result.Ticket
		if e != nil || v.ticket == "" {
			return out, stage("sfu_subscribe")
		}
		out.SDP = result.SDP
	} else {
		v.output, err = f.video.newOutput()
		if err != nil {
			return out, stage("codec")
		}
		v.pc, out.SDP, err = negotiate(ctx, v.output.track, r.SDP, audio)
		if err == stage("codec") {
			return out, err
		}
		if err != nil {
			return out, stage("webrtc")
		}
		v.pc.OnConnectionStateChange(func(state rtc.PeerConnectionState) {
			if state == rtc.PeerConnectionStateConnected {
				f.video.start(v.output)
			}
		})
	}
	if ctx.Err() != nil {
		return out, ctx.Err()
	}
	out.Lease = rand.Text()
	v.expires = time.Now().Add(45 * time.Second)
	p.mu.Lock()
	f.served = true
	p.viewers[out.Lease] = v
	p.mu.Unlock()
	ok = true
	return out, nil
}

func (p *pool) handle(ctx context.Context, r request, c cloud) (response, error) {
	if r.Owner == "" {
		return response{}, unavailable
	}
	if r.Action == "local" || r.Action == "remote" {
		if r.Source == "" || r.Action == "local" && r.SDP == "" {
			return response{}, unavailable
		}
		return p.start(ctx, r, c)
	}
	p.mu.Lock()
	v := p.viewers[r.Lease]
	if v == nil || v.owner != r.Owner || !v.expires.After(time.Now()) {
		p.mu.Unlock()
		return response{}, unavailable
	}
	if r.Action == "renew" && (p.feeds[v.key] != v.feed || (v.listening && v.feed.audio.aac && v.feed.audio.pipe.Load() == nil)) {
		p.mu.Unlock()
		return response{}, unavailable
	}
	if r.Action == "close" {
		delete(p.viewers, r.Lease)
	} else {
		v.expires = time.Now().Add(45 * time.Second)
	}
	p.mu.Unlock()
	switch r.Action {
	case "close":
		p.release(v)
	case "renew":
	case "answer":
		if v.ticket == "" {
			return response{}, unavailable
		}
		_, err := c.call(ctx, signal{Action: "answer", Ticket: v.ticket, SDP: r.SDP})
		if err != nil {
			return response{}, stage("sfu_answer")
		}
		f := v.feed
		f.mu.Lock()
		if f.videoPub.publisher != nil {
			f.video.start(f.videoPub.output)
			f.video.mu.Lock()
			f.video.ask()
			f.video.mu.Unlock()
		}
		f.mu.Unlock()
	default:
		return response{}, unavailable
	}
	return response{}, nil
}

func (p *pool) expire(now time.Time) {
	var expired []*viewer
	p.mu.Lock()
	for id, v := range p.viewers {
		if !v.expires.After(now) {
			expired = append(expired, v)
			delete(p.viewers, id)
		}
	}
	p.mu.Unlock()
	for _, v := range expired {
		p.release(v)
	}

	var idle []*feed
	p.mu.Lock()
	for key, f := range p.feeds {
		if f.refs == 0 && !f.idleUntil.IsZero() && !f.idleUntil.After(now) {
			delete(p.feeds, key)
			idle = append(idle, f)
		}
	}
	p.mu.Unlock()
	for _, f := range idle {
		f.stop()
	}
}
