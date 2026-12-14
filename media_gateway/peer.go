package main

import (
	"context"
	"net"
	"slices"
	"strings"

	rtc "github.com/pion/webrtc/v4"
)

// An empty offer selects an outbound SFU publication. LAN viewers offer
// recvonly tracks and never need a public ICE server.
func negotiate(ctx context.Context, track *rtc.TrackLocalStaticRTP, offer string, audio *rtc.TrackLocalStaticRTP) (*rtc.PeerConnection, string, error) {
	var settings rtc.SettingEngine
	settings.SetIPFilter(func(ip net.IP) bool { return ip.IsPrivate() })
	if offer != "" {
		settings.SetRemoteIPFilter(func(ip net.IP) bool { return ip.IsPrivate() })
	}
	pc, err := rtc.NewAPI(rtc.WithSettingEngine(settings)).NewPeerConnection(rtc.Configuration{})
	if err != nil {
		return nil, "", err
	}
	ok := false
	defer func() {
		if !ok {
			pc.Close()
		}
	}()
	if offer != "" {
		if err = pc.SetRemoteDescription(rtc.SessionDescription{Type: rtc.SDPTypeOffer, SDP: offer}); err != nil {
			return nil, "", err
		}
	}
	var sender *rtc.RTPSender
	if offer == "" {
		tx, e := pc.AddTransceiverFromTrack(track, rtc.RTPTransceiverInit{Direction: rtc.RTPTransceiverDirectionSendonly})
		if e != nil {
			return nil, "", e
		}
		pt := rtc.PayloadType(106)
		switch track.Codec().MimeType {
		case rtc.MimeTypeH265:
			pt = 116
		case rtc.MimeTypeOpus:
			pt = 111
		case rtc.MimeTypePCMU:
			pt = 0
		case rtc.MimeTypePCMA:
			pt = 8
		}
		codecs := []rtc.RTPCodecParameters{{RTPCodecCapability: track.Codec(), PayloadType: pt}}
		if e = tx.SetCodecPreferences(codecs); e != nil {
			return nil, "", e
		}
		sender = tx.Sender()
	} else {
		sender, err = pc.AddTrack(track)
		if err != nil {
			return nil, "", err
		}
		// Pion otherwise discovers a missing decoder asynchronously after
		// returning an answer, leaving the viewer waiting for a frame.
		if !slices.ContainsFunc(sender.GetParameters().Codecs, func(c rtc.RTPCodecParameters) bool {
			return strings.EqualFold(c.MimeType, track.Codec().MimeType)
		}) {
			return nil, "", stage("codec")
		}
	}
	go drain(sender)
	if audio != nil {
		sound, err := pc.AddTrack(audio)
		if err != nil {
			return nil, "", err
		}
		go drain(sound)
	}
	var local rtc.SessionDescription
	if offer == "" {
		local, err = pc.CreateOffer(nil)
	} else {
		local, err = pc.CreateAnswer(nil)
	}
	if err != nil {
		return nil, "", err
	}
	done := rtc.GatheringCompletePromise(pc)
	if err = pc.SetLocalDescription(local); err != nil {
		return nil, "", err
	}
	select {
	case <-ctx.Done():
		return nil, "", ctx.Err()
	case <-done:
	}
	ok = true
	return pc, pc.LocalDescription().SDP, nil
}

func drain(sender *rtc.RTPSender) {
	buf := make([]byte, 2048)
	for {
		if _, _, err := sender.Read(buf); err != nil {
			return
		}
	}
}
