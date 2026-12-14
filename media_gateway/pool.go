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
	track              *rtc.TrackLocalStaticRTP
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
	return &viewer{key: key, owner: r.Owner, feed: f}
}

func (p *pool) release(v *viewer) {
	f := v.feed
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
		track, err := rtc.NewTrackLocalStaticRTP(rtc.RTPCodecCapability{MimeType: rtc.MimeTypeH264, ClockRate: 90000, SDPFmtpLine: "level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42e01f"}, "video", "camera")
		if err == nil {
			f.track = track
			f.stop, err = p.open(r.Source, f, func() {
				p.mu.Lock()
				if p.feeds[v.key] == f {
					delete(p.feeds, v.key)
				}
				p.mu.Unlock()
			})
		}
		if err != nil {
			f.mu.Unlock()
			return response{}, err
		}
	}
	var audio *rtc.TrackLocalStaticRTP
	if r.Audio {
		if f.audio == nil {
			f.mu.Unlock()
			return response{}, unavailable
		}
		if err := f.audio.acquire(); err != nil {
			f.mu.Unlock()
			return response{}, err
		}
		v.listening = true
		audio = f.audio.track
	}
	sub := signal{Action: "subscribe"}
	if r.Action == "remote" {
		if err := f.videoPub.acquire(ctx, c, f.track); err != nil {
			f.mu.Unlock()
			return response{}, err
		}
		v.remote = true
		sub.Ticket = f.videoPub.ticket
		if audio != nil {
			if err := f.audioPub.acquire(ctx, c, audio); err != nil {
				f.mu.Unlock()
				return response{}, err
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
			return out, unavailable
		}
		out.SDP = result.SDP
	} else {
		v.pc, out.SDP, err = negotiate(ctx, f.track, r.SDP, audio)
		if err != nil {
			return out, err
		}
	}
	if ctx.Err() != nil {
		return out, ctx.Err()
	}
	out.Lease = rand.Text()
	v.expires = time.Now().Add(45 * time.Second)
	p.mu.Lock()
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
		return response{}, err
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
}
