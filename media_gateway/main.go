package main

import (
	"context"
	"crypto/aes"
	"crypto/cipher"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"io"
	"log"
	"net/http"
	"os"
	"regexp"
	"time"
)

type stage string

func (s stage) Error() string { return string(s) }

type request struct {
	Audio                                              bool
	Action, Owner, Source, SDP, Lease, Instance, Token string
}
type response struct {
	SDP   string `json:"sdp,omitempty"`
	Lease string `json:"lease,omitempty"`
}

var instancePattern = regexp.MustCompile("^[a-f0-9]{32}$")

func server(p *pool, token string) http.HandlerFunc {
	key := sha256.Sum256([]byte(token))
	block, _ := aes.NewCipher(key[:])
	aead, err := cipher.NewGCMWithRandomNonce(block)
	if err != nil {
		panic(err)
	}
	return func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "POST" || len(token) < 32 {
			w.WriteHeader(403)
			return
		}
		body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, 131072))
		if err != nil || len(body) < aead.Overhead() {
			w.WriteHeader(400)
			return
		}
		raw, err := aead.Open(nil, nil, body, []byte("request"))
		if err != nil {
			w.WriteHeader(403)
			return
		}
		var input request
		if json.Unmarshal(raw, &input) != nil {
			w.WriteHeader(400)
			return
		}
		var c cloud
		if instancePattern.MatchString(input.Instance) {
			c = cloud{"https://hombee.app/api/doorbells/instances/" + input.Instance + "/media", input.Token}
		}
		ctx, cancel := context.WithTimeout(r.Context(), 12*time.Second)
		defer cancel()
		result, err := p.handle(ctx, input, c)
		if err != nil {
			var failure stage
			if !errors.As(err, &failure) {
				failure = "session"
			}
			log.Printf("Media unavailable (%s)", failure)
			w.Header().Set("X-Hombee-Media-Error", string(failure))
			w.WriteHeader(503)
			return
		}
		reply, err := json.Marshal(result)
		if err != nil {
			w.WriteHeader(500)
			return
		}
		w.Header().Set("Content-Type", "application/octet-stream")
		_, _ = w.Write(aead.Seal(nil, nil, reply, append([]byte("response"), body[:12]...)))
	}
}

func main() {
	data, err := os.ReadFile("/data/options.json")
	var options struct{ Token string }
	if err != nil || json.Unmarshal(data, &options) != nil || len(options.Token) < 32 {
		os.Exit(1)
	}
	p := newPool()
	go func() {
		for now := range time.Tick(5 * time.Second) {
			p.expire(now)
		}
	}()
	s := http.Server{Addr: "127.0.0.1:19846", Handler: server(p, options.Token), ReadTimeout: 4 * time.Second, WriteTimeout: 15 * time.Second, IdleTimeout: 30 * time.Second}
	if s.ListenAndServe() != nil {
		os.Exit(1)
	}
}
