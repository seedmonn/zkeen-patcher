package main

import (
	"strings"
	"fmt"
	"bytes"
	"io"
	"os"
	"testing"

	router "github.com/v2fly/v2ray-core/v5/app/router/routercommon"
)

func TestParseExtraIP_IPv4(t *testing.T) {
	c, err := parseExtraIP("1.2.3.4")
	if err != nil {
		t.Fatalf("unexpected err: %v", err)
	}
	if got := len(c.Ip); got != 4 {
		t.Fatalf("Ip len=%d, want 4", got)
	}
	if c.Prefix != 32 {
		t.Fatalf("Prefix=%d, want 32", c.Prefix)
	}
	if c.Ip[0] != 1 || c.Ip[1] != 2 || c.Ip[2] != 3 || c.Ip[3] != 4 {
		t.Fatalf("Ip=%v, want 1.2.3.4", c.Ip)
	}
}

func TestParseExtraIP_IPv4CIDR(t *testing.T) {
	c, err := parseExtraIP("10.0.0.0/8")
	if err != nil {
		t.Fatalf("unexpected err: %v", err)
	}
	if len(c.Ip) != 4 || c.Prefix != 8 {
		t.Fatalf("got Ip=%v Prefix=%d", c.Ip, c.Prefix)
	}
}

func TestPublicExtraIPs_AllValidIPv4CIDRs(t *testing.T) {
	if len(publicExtraIPs) == 0 {
		t.Fatalf("expected non-empty publicExtraIPs")
	}
	for _, s := range publicExtraIPs {
		c, err := parseExtraIP(s)
		if err != nil {
			t.Fatalf("publicExtraIPs %q invalid: %v", s, err)
		}
		if len(c.Ip) != 4 || c.Prefix == 0 || c.Prefix > 32 {
			t.Fatalf("publicExtraIPs %q bad CIDR: Ip=%v Prefix=%d", s, c.Ip, c.Prefix)
		}
	}
}

func TestParseExtraIP_RejectsIPv6(t *testing.T) {
	for _, s := range []string{"2001:db8::1", "2001:db8::/32", "::1"} {
		c, err := parseExtraIP(s)
		if err == nil {
			t.Fatalf("%q: expected error, got CIDR Ip=%v Prefix=%d", s, c.Ip, c.Prefix)
		}
		if c != nil {
			t.Fatalf("%q: expected nil CIDR on error", s)
		}
	}
}

func TestParseExtraIP_RejectsInvalid(t *testing.T) {
	for _, s := range []string{"", "not-an-ip", "999.0.0.1", "1.2.3.0/99"} {
		if _, err := parseExtraIP(s); err == nil {
			t.Fatalf("%q: expected error", s)
		}
	}
}

func TestParseExtraIP_IPv4MappedAccepted(t *testing.T) {
	// Go ParseIP maps ::ffff:a.b.c.d to IPv4; To4 succeeds — accept as IPv4.
	c, err := parseExtraIP("::ffff:8.8.8.8")
	if err != nil {
		t.Fatalf("unexpected err: %v", err)
	}
	if len(c.Ip) != 4 || c.Prefix != 32 {
		t.Fatalf("got Ip=%v Prefix=%d", c.Ip, c.Prefix)
	}
}

func TestPatchZkeenip_ExtraYouTubeIPsGoToYouTubeSection(t *testing.T) {
	zkeenip := &router.GeoIPList{Entry: []*router.GeoIP{
		{CountryCode: "YOUTUBE", Cidr: []*router.CIDR{
			{Ip: []byte{172, 217, 16, 142}, Prefix: 32},
		}},
		{CountryCode: "NETFLIX", Cidr: []*router.CIDR{
			{Ip: []byte{8, 8, 4, 4}, Prefix: 32},
		}},
	}}

	orig := extraYouTubeIPs
	extraYouTubeIPs = []string{"203.0.113.7", "203.0.113.7"} // dup must collapse
	defer func() { extraYouTubeIPs = orig }()

	var out *router.GeoIPList
	captureStdout(t, func() { out = patchZkeenip(zkeenip) })

	if len(out.Entry) != 2 || out.Entry[0].CountryCode != sectionIP || out.Entry[1].CountryCode != sectionYouTube {
		t.Fatalf("sections = %+v, want [IP YOUTUBE]", out.Entry)
	}
	yt := out.Entry[1]
	var found bool
	for _, c := range yt.Cidr {
		if string(c.Ip) == string([]byte{203, 0, 113, 7}) && c.Prefix == 32 {
			found = true
		}
	}
	if !found {
		t.Fatalf("YOUTUBE missing 203.0.113.7/32, got %+v", yt.Cidr)
	}
	if len(yt.Cidr) != 2 {
		t.Fatalf("YOUTUBE CIDRs = %d, want 2 (upstream + deduped extra)", len(yt.Cidr))
	}
	ip := out.Entry[0]
	if len(ip.Cidr) != 1 {
		t.Fatalf("IP section = %d CIDRs, want 1 — extra YouTube IP must not leak into IP", len(ip.Cidr))
	}
}

// captureStdout runs fn with os.Stdout redirected into a pipe and returns what
// it printed — patcher helpers log their progress to stdout, and tests capture
// (and discard) it to keep `go test` output clean. The deferred restore also
// runs when fn fails the test via t.Fatalf (runtime.Goexit).
func captureStdout(t *testing.T, fn func()) string {
	t.Helper()
	orig := os.Stdout
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatalf("os.Pipe: %v", err)
	}
	// Release both pipe FDs and restore stdout on every exit path — return,
	// panic, and Goexit past the explicit Close below. A deferred Close of an
	// already-closed FD only returns an error, which is harmless here.
	defer r.Close()
	defer w.Close()
	defer func() { os.Stdout = orig }()
	os.Stdout = w

	// Drain while fn runs: an undrained pipe buffers only ~16KiB, so a chatty
	// fn would block inside its own Printf long before ReadAll could run.
	var captured bytes.Buffer
	drained := make(chan struct{})
	go func() {
		defer close(drained)
		_, _ = io.Copy(&captured, r) // read error only on Close races; keep what we got
	}()

	fn()
	if err := w.Close(); err != nil {
		t.Fatalf("close pipe writer: %v", err)
	}
	<-drained
	return captured.String()
}

func TestInjectExtra_DeepmindInDomainsAndRedditInDirect(t *testing.T) {
	dlc := &router.GeoSiteList{Entry: []*router.GeoSite{
		{CountryCode: "GOOGLE-DEEPMIND", Domain: []*router.Domain{
			{Type: router.Domain_RootDomain, Value: "gemini.google.com"},
		}},
		{CountryCode: "REDDIT", Domain: []*router.Domain{
			{Type: router.Domain_RootDomain, Value: "reddit.com"},
			{Type: router.Domain_RootDomain, Value: "redd.it"},
		}},
	}}
	merged := &router.GeoSiteList{Entry: []*router.GeoSite{
		{CountryCode: sectionDomains, Domain: []*router.Domain{
			{Type: router.Domain_RootDomain, Value: "example.com"},
		}},
	}}

	var out *router.GeoSiteList
	captureStdout(t, func() {
		out = injectExtra(merged, dlc, injectSections, nil)
		out = addDirectSection(out, dlc, nil, directDlcSections)
	})

	if len(out.Entry) != 2 || out.Entry[0].CountryCode != sectionDomains || out.Entry[1].CountryCode != sectionDirect {
		t.Fatalf("expected [DOMAINS DIRECT], got %+v", out.Entry)
	}
	domSet := map[string]bool{}
	for _, d := range out.Entry[0].Domain {
		domSet[d.Value] = true
	}
	dirSet := map[string]bool{}
	for _, d := range out.Entry[1].Domain {
		dirSet[d.Value] = true
	}
	if !domSet["gemini.google.com"] {
		t.Fatalf("DOMAINS missing gemini.google.com")
	}
	if domSet["reddit.com"] || domSet["redd.it"] {
		t.Fatalf("DOMAINS must not contain Reddit domains (they belong in DIRECT)")
	}
	if !dirSet["reddit.com"] || !dirSet["redd.it"] {
		t.Fatalf("DIRECT missing Reddit domains: %+v", out.Entry[1].Domain)
	}
}

func TestAddDirectSection_CreatesSectionAndRemovesFromDomains(t *testing.T) {
	merged := &router.GeoSiteList{Entry: []*router.GeoSite{
		{
			CountryCode: sectionDomains,
			Domain: []*router.Domain{
				{Type: router.Domain_RootDomain, Value: "example.com"},
				{Type: router.Domain_RootDomain, Value: "grabcad.com"},
				{Type: router.Domain_RootDomain, Value: "other.com"},
			},
		},
		{
			CountryCode: sectionYouTube,
			Domain: []*router.Domain{
				{Type: router.Domain_RootDomain, Value: "youtube.com"},
			},
		},
	}}

	directList := []string{"grabcad.com", "grabcad.com", "direct-site.org"}
	var out *router.GeoSiteList
	captureStdout(t, func() {
		out = addDirectSection(merged, nil, directList, nil)
	})

	if len(out.Entry) != 3 {
		t.Fatalf("entries count = %d, want 3 (DOMAINS, YOUTUBE, DIRECT)", len(out.Entry))
	}

	// Verify DOMAINS had grabcad.com removed
	domEntry := out.Entry[0]
	if domEntry.CountryCode != sectionDomains {
		t.Fatalf("entry[0] = %s, want %s", domEntry.CountryCode, sectionDomains)
	}
	for _, d := range domEntry.Domain {
		if d.Value == "grabcad.com" {
			t.Fatalf("DOMAINS still contains grabcad.com: %+v", domEntry.Domain)
		}
	}
	if len(domEntry.Domain) != 2 {
		t.Fatalf("DOMAINS domain count = %d, want 2", len(domEntry.Domain))
	}

	// Verify DIRECT section
	directEntry := out.Entry[2]
	if directEntry.CountryCode != sectionDirect {
		t.Fatalf("entry[2] = %s, want %s", directEntry.CountryCode, sectionDirect)
	}
	if len(directEntry.Domain) != 2 {
		t.Fatalf("DIRECT domain count = %d, want 2 (deduped)", len(directEntry.Domain))
	}
	if directEntry.Domain[0].Value != "grabcad.com" || directEntry.Domain[0].Type != router.Domain_RootDomain {
		t.Fatalf("DIRECT[0] = %+v, want RootDomain grabcad.com", directEntry.Domain[0])
	}
	if directEntry.Domain[1].Value != "direct-site.org" || directEntry.Domain[1].Type != router.Domain_RootDomain {
		t.Fatalf("DIRECT[1] = %+v, want RootDomain direct-site.org", directEntry.Domain[1])
	}
}

func TestAddDirectSection_CopiesFromDlc(t *testing.T) {
	dlc := &router.GeoSiteList{Entry: []*router.GeoSite{
		{
			CountryCode: "AVITO",
			Domain: []*router.Domain{
				{Type: router.Domain_RootDomain, Value: "avito.ru"},
				{Type: router.Domain_Plain, Value: "avito.st"},
			},
		},
		{
			CountryCode: "ALIBABA",
			Domain: []*router.Domain{
				{Type: router.Domain_RootDomain, Value: "taobao.com"},
			},
		},
	}}
	merged := &router.GeoSiteList{Entry: []*router.GeoSite{
		{
			CountryCode: sectionDomains,
			Domain: []*router.Domain{
				{Type: router.Domain_RootDomain, Value: "example.com"},
				{Type: router.Domain_RootDomain, Value: "avito.ru"},
			},
		},
	}}

	directList := []string{"grabcad.com"}
	var out *router.GeoSiteList
	captureStdout(t, func() {
		out = addDirectSection(merged, dlc, directList, []string{"AVITO", "ALIBABA"})
	})

	if len(out.Entry) != 2 {
		t.Fatalf("entries count = %d, want 2 (DOMAINS, DIRECT)", len(out.Entry))
	}

	// DOMAINS should have avito.ru removed
	domEntry := out.Entry[0]
	if len(domEntry.Domain) != 1 || domEntry.Domain[0].Value != "example.com" {
		t.Fatalf("DOMAINS domain not filtered: %+v", domEntry.Domain)
	}

	// DIRECT section must contain grabcad.com + AVITO domains + ALIBABA domains
	directEntry := out.Entry[1]
	if directEntry.CountryCode != sectionDirect {
		t.Fatalf("entry[1] = %s, want %s", directEntry.CountryCode, sectionDirect)
	}
	if len(directEntry.Domain) != 4 {
		t.Fatalf("DIRECT domain count = %d, want 4 (grabcad.com, avito.ru, avito.st, taobao.com)", len(directEntry.Domain))
	}
	wantValues := []string{"grabcad.com", "avito.ru", "avito.st", "taobao.com"}
	for i, want := range wantValues {
		if directEntry.Domain[i].Value != want {
			t.Fatalf("DIRECT[%d] = %q, want %q", i, directEntry.Domain[i].Value, want)
		}
	}
}

func TestAddDirectSection_EmptyCreatesEmptySection(t *testing.T) {
	merged := &router.GeoSiteList{}
	var out *router.GeoSiteList
	captureStdout(t, func() {
		out = addDirectSection(merged, nil, nil, nil)
	})

	if len(out.Entry) != 1 || out.Entry[0].CountryCode != sectionDirect {
		t.Fatalf("expected 1 entry with %s, got %+v", sectionDirect, out.Entry)
	}
	if len(out.Entry[0].Domain) != 0 {
		t.Fatalf("expected empty domains, got %d", len(out.Entry[0].Domain))
	}
}

func TestPatchZkeenip_DropsRUSection(t *testing.T) {
	zkeenip := &router.GeoIPList{Entry: []*router.GeoIP{
		{CountryCode: "YOUTUBE", Cidr: []*router.CIDR{
			{Ip: []byte{172, 217, 16, 142}, Prefix: 32},
		}},
		{CountryCode: "CLOUDFLARE", Cidr: []*router.CIDR{
			{Ip: []byte{1, 1, 1, 0}, Prefix: 24},
		}},
		{CountryCode: "RU", Cidr: []*router.CIDR{
			{Ip: []byte{77, 88, 55, 0}, Prefix: 24},
		}},
		{CountryCode: "CN", Cidr: []*router.CIDR{
			{Ip: []byte{0, 0, 0, 0}, Prefix: 32},
		}},
	}}

	var out *router.GeoIPList
	captureStdout(t, func() { out = patchZkeenip(zkeenip) })

	if len(out.Entry) != 2 || out.Entry[0].CountryCode != sectionIP || out.Entry[1].CountryCode != sectionYouTube {
		t.Fatalf("sections = %+v, want [IP YOUTUBE]", out.Entry)
	}
	if len(out.Entry[0].Cidr) != 1 || len(out.Entry[1].Cidr) != 1 {
		t.Fatalf("counts IP=%d YT=%d, want 1/1 (RU must be dropped, not merged into IP)", len(out.Entry[0].Cidr), len(out.Entry[1].Cidr))
	}
	if string(out.Entry[0].Cidr[0].Ip) != string([]byte{1, 1, 1, 0}) {
		t.Fatalf("unexpected IP entry: %v", out.Entry[0].Cidr[0].Ip)
	}
}

func TestValidateBuildOutputs_FailClosed(t *testing.T) {
	makeDomains := func(n int) []*router.Domain {
		out := make([]*router.Domain, n)
		for i := range out {
			out[i] = &router.Domain{Type: router.Domain_RootDomain, Value: "d" + string(rune('a'+(i%26))) + ".example"}
		}
		return out
	}
	makeCIDRs := func(n int) []*router.CIDR {
		out := make([]*router.CIDR, n)
		for i := range out {
			out[i] = &router.CIDR{Ip: []byte{10, byte(i >> 8), byte(i & 0xff), 0}, Prefix: 24}
		}
		return out
	}
	validSite := &router.GeoSiteList{Entry: []*router.GeoSite{
		{CountryCode: sectionDomains, Domain: makeDomains(120)},
		{CountryCode: sectionYouTube, Domain: makeDomains(20)},
		{CountryCode: sectionDirect, Domain: makeDomains(60)},
	}}
	validIP := &router.GeoIPList{Entry: []*router.GeoIP{
		{CountryCode: sectionIP, Cidr: makeCIDRs(150)},
		{CountryCode: sectionYouTube, Cidr: makeCIDRs(4)},
	}}
	if err := validateBuildOutputs(validSite, validIP, 30); err != nil {
		t.Fatalf("expected valid build to pass, got: %v", err)
	}
	// Hardcoded extraIPs (30) must not hide empty upstream IP list (30 < 30+100)
	onlyHardcodedIP := &router.GeoIPList{Entry: []*router.GeoIP{
		{CountryCode: sectionIP, Cidr: makeCIDRs(30)},
		{CountryCode: sectionYouTube, Cidr: makeCIDRs(4)},
	}}
	if err := validateBuildOutputs(validSite, onlyHardcodedIP, 30); err == nil {
		t.Fatalf("expected error when IP only contains hardcoded extras")
	}
	// Unexpected RU section must fail closed
	withRU := &router.GeoIPList{Entry: []*router.GeoIP{
		{CountryCode: sectionIP, Cidr: makeCIDRs(150)},
		{CountryCode: sectionYouTube, Cidr: makeCIDRs(4)},
		{CountryCode: "RU", Cidr: makeCIDRs(120)},
	}}
	if err := validateBuildOutputs(validSite, withRU, 30); err == nil {
		t.Fatalf("expected error when dropped RU section is present")
	}
	// Empty YOUTUBE geosite must fail closed
	emptyYT := &router.GeoSiteList{Entry: []*router.GeoSite{
		{CountryCode: sectionDomains, Domain: makeDomains(120)},
		{CountryCode: sectionYouTube, Domain: nil},
		{CountryCode: sectionDirect, Domain: makeDomains(60)},
	}}
	if err := validateBuildOutputs(emptyYT, validIP, 30); err == nil {
		t.Fatalf("expected error when YOUTUBE geosite is empty")
	}
}

func TestValidateBuildInputs_FailClosed(t *testing.T) {
	makeDomains := func(n int) []*router.Domain {
		out := make([]*router.Domain, n)
		for i := range out {
			out[i] = &router.Domain{Type: router.Domain_RootDomain, Value: "d" + string(rune('a'+(i%26))) + ".example"}
		}
		return out
	}
	validZkeen := &router.GeoSiteList{Entry: []*router.GeoSite{
		{CountryCode: sectionDomains, Domain: makeDomains(150)},
		{CountryCode: sectionYouTube, Domain: makeDomains(5)},
	}}
	validMatched := &router.GeoSiteList{Entry: []*router.GeoSite{
		{CountryCode: sectionDomains, Domain: makeDomains(200)},
		{CountryCode: sectionYouTube, Domain: makeDomains(20)},
	}}
	validDlc := &router.GeoSiteList{Entry: []*router.GeoSite{
		{CountryCode: "TIKTOK", Domain: makeDomains(3)},
		{CountryCode: "YANDEX", Domain: makeDomains(3)},
	}}

	if err := validateBuildInputs(validZkeen, validMatched, validDlc, []string{"TIKTOK"}, []string{"YANDEX"}); err != nil {
		t.Fatalf("expected valid inputs to pass, got: %v", err)
	}
	// Empty zkeen.dat alongside a large geosite-matched must fail closed
	emptyZkeen := &router.GeoSiteList{Entry: []*router.GeoSite{
		{CountryCode: sectionDomains, Domain: nil},
	}}
	if err := validateBuildInputs(emptyZkeen, validMatched, validDlc, []string{"TIKTOK"}, []string{"YANDEX"}); err == nil {
		t.Fatalf("expected error when zkeen-patched is empty despite large geosite-matched")
	}
	// Empty geosite-matched must fail closed
	emptyMatched := &router.GeoSiteList{Entry: []*router.GeoSite{
		{CountryCode: sectionDomains, Domain: nil},
	}}
	if err := validateBuildInputs(validZkeen, emptyMatched, validDlc, []string{"TIKTOK"}, []string{"YANDEX"}); err == nil {
		t.Fatalf("expected error when geosite-matched is empty")
	}
	// Missing required DLC inject section must fail closed
	if err := validateBuildInputs(validZkeen, validMatched, validDlc, []string{"TIKTOK", "MISSING-INJECT"}, []string{"YANDEX"}); err == nil {
		t.Fatalf("expected error when required DLC inject section is missing")
	}
	// Missing required DLC DIRECT section must fail closed
	if err := validateBuildInputs(validZkeen, validMatched, validDlc, []string{"TIKTOK"}, []string{"YANDEX", "MISSING-DIRECT"}); err == nil {
		t.Fatalf("expected error when required DLC DIRECT section is missing")
	}
}

func TestDirectDomains_IncludesXiaomiAndEsap(t *testing.T) {
	want := map[string]bool{
		"rus-api-bak.ot.miui.com":           false,
		"cdn.esap.ru":                       false,
		"ru-idm.api.io.mi.com":              false,
		"ru.resolver.msg.global.xiaomi.net": false,
		"ocsp2.apple.com":                   false,
		"mesu.apple.com":                    false,
	}
	for _, d := range directDomains {
		if _, ok := want[d]; ok {
			want[d] = true
		}
	}
	for d, found := range want {
		if !found {
			t.Fatalf("directDomains missing %q", d)
		}
	}
}

func TestValidateRawZkeen_RejectsEachEmptySectionBeforeMerge(t *testing.T) {
	makeDomains := func(n int) []*router.Domain {
		out := make([]*router.Domain, n)
		for i := range out {
			out[i] = &router.Domain{Type: router.Domain_RootDomain, Value: fmt.Sprintf("d%d.example", i)}
		}
		return out
	}
	build := func(domN, otherN, polN, ytN int) *router.GeoSiteList {
		return &router.GeoSiteList{Entry: []*router.GeoSite{
			{CountryCode: "DOMAINS", Domain: makeDomains(domN)},
			{CountryCode: "OTHER", Domain: makeDomains(otherN)},
			{CountryCode: "POLITIC", Domain: makeDomains(polN)},
			{CountryCode: "YOUTUBE", Domain: makeDomains(ytN)},
		}}
	}
	if err := validateRawZkeen(build(200, 300, 80, 5)); err != nil {
		t.Fatalf("expected valid raw zkeen to pass, got: %v", err)
	}
	for _, tc := range []struct {
		name                   string
		domN, otherN, polN, yt int
	}{
		{"empty_DOMAINS", 0, 500, 100, 5},
		{"empty_OTHER", 500, 0, 100, 5},
		{"empty_POLITIC", 500, 500, 0, 5},
		{"empty_YOUTUBE", 500, 500, 100, 0},
	} {
		if err := validateRawZkeen(build(tc.domN, tc.otherN, tc.polN, tc.yt)); err == nil {
			t.Fatalf("case %s: expected error before merge, got nil", tc.name)
		}
	}
}

func TestPatchZkeen_ReplacesPlainSignalSubstring(t *testing.T) {
	raw := &router.GeoSiteList{Entry: []*router.GeoSite{
		{CountryCode: "DOMAINS", Domain: []*router.Domain{
			{Type: router.Domain_Plain, Value: "signal"},
			{Type: router.Domain_RootDomain, Value: "example.org"},
		}},
		{CountryCode: "YOUTUBE", Domain: []*router.Domain{
			{Type: router.Domain_RootDomain, Value: "youtube.com"},
		}},
	}}
	patched := patchZkeen(raw)
	var doms []*router.Domain
	for _, e := range patched.Entry {
		if e.CountryCode == sectionDomains {
			doms = e.Domain
		}
	}
	matchesHost := func(host string) bool {
		host = strings.ToLower(host)
		for _, d := range doms {
			v := strings.ToLower(d.Value)
			switch d.Type {
			case router.Domain_Plain:
				if strings.Contains(host, v) {
					return true
				}
			case router.Domain_RootDomain:
				if host == v || strings.HasSuffix(host, "."+v) {
					return true
				}
			case router.Domain_Full:
				if host == v {
					return true
				}
			}
		}
		return false
	}
	for _, want := range []string{"signal.org", "chat.signal.org", "signal.me", "whispersystems.org"} {
		if !matchesHost(want) {
			t.Fatalf("expected Signal host %q to remain matched", want)
		}
	}
	for _, nonSignal := range []string{"signaling.bitrix24.tech", "api.onesignal.com", "signalrgb.com"} {
		if matchesHost(nonSignal) {
			t.Fatalf("non-Signal host %q must NOT match after replacing plain:signal", nonSignal)
		}
	}
}

func TestSuffixOverlapCount_DetectsSubsumedSubdomains(t *testing.T) {
	domains := []*router.Domain{
		{Type: router.Domain_RootDomain, Value: "googleapis.com"},
		{Type: router.Domain_RootDomain, Value: "mi.com"},
	}
	yt := []*router.Domain{
		{Type: router.Domain_RootDomain, Value: "jnn-pa.googleapis.com"},
		{Type: router.Domain_RootDomain, Value: "youtube.com"},
	}
	direct := []*router.Domain{
		{Type: router.Domain_RootDomain, Value: "ru-ha.mqtt.io.mi.com"},
		{Type: router.Domain_RootDomain, Value: "ru.hlth.io.mi.com"},
		{Type: router.Domain_RootDomain, Value: "www.happ.su"},
	}
	exactYT, suffixYT := suffixOverlapCount(domains, yt)
	if exactYT != 0 || suffixYT != 1 {
		t.Fatalf("DOMAINS vs YOUTUBE: got exact=%d suffix=%d, want exact=0 suffix=1", exactYT, suffixYT)
	}
	exactDir, suffixDir := suffixOverlapCount(domains, direct)
	if exactDir != 0 || suffixDir != 2 {
		t.Fatalf("DOMAINS vs DIRECT: got exact=%d suffix=%d, want exact=0 suffix=2", exactDir, suffixDir)
	}
}

func TestLoadRequiredListFile_RejectsMissingOrEmpty(t *testing.T) {
	if _, err := loadRequiredListFile("/nonexistent/lists/kinopoisk.txt"); err == nil {
		t.Fatalf("expected error for missing required list")
	}
	f, err := os.CreateTemp(t.TempDir(), "empty-*.txt")
	if err != nil {
		t.Fatal(err)
	}
	_, _ = f.WriteString("# comment only\n\n")
	f.Close()
	if _, err := loadRequiredListFile(f.Name()); err == nil {
		t.Fatalf("expected error for empty required list")
	}
}

func TestPatchZkeen_ReplacesBroadPlainSubstrings(t *testing.T) {
	raw := &router.GeoSiteList{Entry: []*router.GeoSite{
		{CountryCode: "DOMAINS", Domain: []*router.Domain{
			{Type: router.Domain_Plain, Value: "cursor"},
			{Type: router.Domain_Plain, Value: "samsung"},
			{Type: router.Domain_Plain, Value: "rezka"},
			{Type: router.Domain_Plain, Value: "intel."},
			{Type: router.Domain_Plain, Value: "gemini."},
			{Type: router.Domain_Plain, Value: "cloudflare"},
			{Type: router.Domain_Plain, Value: "discord"},
			{Type: router.Domain_Plain, Value: "telegram"},
			{Type: router.Domain_Plain, Value: "antigravity"},
			{Type: router.Domain_Plain, Value: "docker"},
			{Type: router.Domain_Plain, Value: "intercom"},
			{Type: router.Domain_RootDomain, Value: "discord.com"},
			{Type: router.Domain_RootDomain, Value: "telegram.org"},
			{Type: router.Domain_RootDomain, Value: "cloudflare.com"},
		}},
		{CountryCode: "YOUTUBE", Domain: []*router.Domain{
			{Type: router.Domain_RootDomain, Value: "youtube.com"},
		}},
	}}
	patched := patchZkeen(raw)
	var doms []*router.Domain
	for _, e := range patched.Entry {
		if e.CountryCode == sectionDomains {
			doms = e.Domain
		}
	}
	matchesHost := func(host string) bool {
		host = strings.ToLower(host)
		for _, d := range doms {
			v := strings.ToLower(d.Value)
			switch d.Type {
			case router.Domain_Plain:
				if strings.Contains(host, v) {
					return true
				}
			case router.Domain_RootDomain:
				if host == v || strings.HasSuffix(host, "."+v) {
					return true
				}
			case router.Domain_Full:
				if host == v {
					return true
				}
			}
		}
		return false
	}
	for _, want := range []string{
		"cursor.com", "api.cursor.sh", "samsung.com", "asset.samsungvisioncloud.com",
		"hdrezka.ag", "intel.com", "docker.io", "intercom.com", "betterdiscord.app",
	} {
		if !matchesHost(want) {
			t.Fatalf("expected target host %q to stay matched", want)
		}
	}
	for _, bad := range []string{
		"mobile-maps-cursors.s3.yandex.net", "www.samsungstore.ru", "berezka-tender.ru",
		"profintel.ru", "capgemini.com", "cloudflaret.ru", "letelegramme.fr",
		"antigravitybatteries.com", "docker.ru", "intercomp.ru",
	} {
		if matchesHost(bad) {
			t.Fatalf("false-positive host %q must NOT match after narrowing broad plain rules", bad)
		}
	}
}

func TestAddDirectSection_FullPrefixAndExclusions(t *testing.T) {
	merged := &router.GeoSiteList{Entry: []*router.GeoSite{
		{CountryCode: sectionDomains, Domain: []*router.Domain{
			{Type: router.Domain_RootDomain, Value: "imgur.com"},
			{Type: router.Domain_Full, Value: "fonts.gstatic.com"},
			{Type: router.Domain_RootDomain, Value: "gstatic.com"},
			{Type: router.Domain_RootDomain, Value: "example.org"},
		}},
	}}
	dlc := &router.GeoSiteList{Entry: []*router.GeoSite{
		{CountryCode: "REDDIT", Domain: []*router.Domain{
			{Type: router.Domain_RootDomain, Value: "reddit.com"},
			{Type: router.Domain_RootDomain, Value: "redditstatus.com"},
		}},
		{CountryCode: "CATEGORY-GOV-RU", Domain: []*router.Domain{
			{Type: router.Domain_RootDomain, Value: "gosuslugi.ru"},
			{Type: router.Domain_RootDomain, Value: "kopeysk-okrug.ru"},
		}},
	}}

	res := addDirectSection(merged, dlc, []string{"full:imgur.com", "full:i.imgur.com", "full:fonts.gstatic.com", "ocsp2.apple.com"}, []string{"REDDIT", "CATEGORY-GOV-RU"})
	var directSec, domSec *router.GeoSite
	for _, e := range res.Entry {
		if e.CountryCode == sectionDirect {
			directSec = e
		}
		if e.CountryCode == sectionDomains {
			domSec = e
		}
	}
	hasRule := func(s *router.GeoSite, typ router.Domain_Type, val string) bool {
		for _, d := range s.Domain {
			if d.Type == typ && strings.EqualFold(d.Value, val) {
				return true
			}
		}
		return false
	}

	if !hasRule(directSec, router.Domain_Full, "imgur.com") || !hasRule(directSec, router.Domain_Full, "i.imgur.com") {
		t.Fatalf("expected full:imgur.com and full:i.imgur.com in DIRECT")
	}
	if !hasRule(domSec, router.Domain_RootDomain, "imgur.com") {
		t.Fatalf("full:imgur.com in DIRECT must NOT strip parent RootDomain imgur.com from DOMAINS")
	}
	if hasRule(domSec, router.Domain_Full, "fonts.gstatic.com") {
		t.Fatalf("exact Domain_Full fonts.gstatic.com should be removed from DOMAINS when added to DIRECT")
	}
	if !hasRule(domSec, router.Domain_RootDomain, "gstatic.com") {
		t.Fatalf("parent RootDomain gstatic.com must remain in DOMAINS")
	}
	if hasRule(directSec, router.Domain_RootDomain, "redditstatus.com") || hasRule(directSec, router.Domain_RootDomain, "kopeysk-okrug.ru") {
		t.Fatalf("excluded/hijacked domains must be dropped from DIRECT")
	}
	if !hasRule(directSec, router.Domain_RootDomain, "reddit.com") || !hasRule(directSec, router.Domain_RootDomain, "gosuslugi.ru") {
		t.Fatalf("valid DIRECT domains reddit.com and gosuslugi.ru must remain")
	}
}

func TestIsYouTube_IncludesExactYtBeOnly(t *testing.T) {
	if !isYouTube(&router.Domain{Type: router.Domain_RootDomain, Value: "yt.be"}) {
		t.Fatalf("expected yt.be to match isYouTube")
	}
	if !isYouTube(&router.Domain{Type: router.Domain_RootDomain, Value: "www.yt.be"}) {
		t.Fatalf("expected www.yt.be to match isYouTube")
	}
	if isYouTube(&router.Domain{Type: router.Domain_RootDomain, Value: "myyt.be"}) {
		t.Fatalf("myyt.be must NOT match isYouTube")
	}
}

func TestPruneCoveredNames_PreservesAttributes(t *testing.T) {
	in := []*router.Domain{
		{Type: router.Domain_RootDomain, Value: "example.com"},
		{Type: router.Domain_RootDomain, Value: "sub.example.com"},
		{Type: router.Domain_Full, Value: "example.com"},
		{Type: router.Domain_Full, Value: "a.example.com"},
		{Type: router.Domain_Full, Value: "tagged.example.com", Attribute: []*router.Domain_Attribute{{Key: "cn"}}},
		{Type: router.Domain_Plain, Value: "example"},
	}
	got := pruneCoveredNames(in)
	if len(got) != 3 {
		t.Fatalf("expected 3 rules preserved (root, tagged full, plain), got %d: %v", len(got), got)
	}
}

func TestPruneCoveredIPv4(t *testing.T) {
	in := []*router.CIDR{
		{Ip: []byte{104, 16, 0, 0}, Prefix: 12},
		{Ip: []byte{104, 18, 1, 0}, Prefix: 24},
		{Ip: []byte{1, 1, 1, 0}, Prefix: 24},
	}
	got := pruneCoveredIPv4(in)
	if len(got) != 2 {
		t.Fatalf("expected 2 CIDRs after pruning covered /24, got %d", len(got))
	}
	if got[0].Prefix != 12 || got[1].Ip[0] != 1 {
		t.Fatalf("unexpected remaining CIDRs: %v", got)
	}
}
