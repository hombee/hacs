package main

import (
	"context"
	"net"

	rtc "github.com/pion/webrtc/v4"
)

// An empty offer selects an outbound SFU publication. LAN viewers offer
// recvonly video and never need a public ICE server.
func negotiate(ctx context.Context, track *rtc.TrackLocalStaticRTP, offer string) (*rtc.PeerConnection, string, error) {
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
		codecs := []rtc.RTPCodecParameters{{RTPCodecCapability: track.Codec(), PayloadType: 106}}
		if e = tx.SetCodecPreferences(codecs); e != nil {
			return nil, "", e
		}
		sender = tx.Sender()
	} else {
		sender, err = pc.AddTrack(track)
		if err != nil {
			return nil, "", err
		}
	}
	go drain(sender)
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
