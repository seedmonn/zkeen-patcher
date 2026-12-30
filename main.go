package main

import (
	"flag"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"strconv"
	"strings"
	"time"

	router "github.com/v2fly/v2ray-core/v5/app/router/routercommon"
	"google.golang.org/protobuf/proto"
)

var youtubeKW = []string{"youtube", "youtu.be", "ytimg", "googlevideo", "withyoutube"}

var extraDomains = []string{
	"rulate.ru", "hentailib.me", "mangalib.me", "cdnlibs.org", "hentaicdn.org",
	"shlib.life", "ranobelib.me", "bllate.org", "z.ai", "computop-paygate.com",
	// International ByteDance / TikTok CDN & mobile API domains omitted from dlc.dat:TIKTOK
	// (upstream keeps them in BYTEDANCE alongside ~900 CN-only domains):
	"ibyteimg.com", "ibytedtos.com", "bytetos.com", "byteeffecttos-g.com",
	"bytegecko-i18n.com", "byteigtm.com", "ibytedapm.com", "byteintl.com",
	"byteintlapi.com", "byteicdn.com", "bytednsdoc.com", "bytefcdn-oversea.com",
	"snssdk.com", "pstatp.com", "sgpstatp.com",
	"amemv.com", "bytedance.com",
}

var directDomains = []string{
	"grabcad.com",
	// RU IoT endpoints resolving to RU IPs but otherwise shadowed by broader mi.com/miui.com/lgthinq.com in DOMAINS:
	"ru-ha.mqtt.io.mi.com", "ru.ha.api.io.mi.com", "ru-v3-global.market.miui.com",
	"ru.hlth.io.mi.com", "ru.watch.iot.mi.com",
	"sdkconfig.rus.xiaomi.com", "sdkconfig.ad.rus.xiaomi.com",
	"mcc.russia.inf.miui.com", "tracking.rus.miui.com",
	"rus-api-bak.ot.miui.com", "cdn.esap.ru",
	"ru-idm.api.io.mi.com", "ru.resolver.msg.global.xiaomi.net",
	"common.iot.ruic.lgthinq.com",
	// Happ support site (unblocked in RU, otherwise routed via ip.dat:IP -> FIN):
	"www.happ.su",
	// Apple OCSP/software-update endpoints (unblocked in RU; avoids partial ip.dat fallback vs default block):
	"ocsp2.apple.com", "mesu.apple.com",
}

// dlc.dat sections copied into DIRECT.
// REDDIT is unblocked in RU but blocks datacenter/VPS IPs (and resolves to Fastly CIDRs in ip.dat:IP),
// so keeping it in DIRECT ensures traffic exits via the client's own ISP IP instead of VPN egress.
var directDlcSections = []string{
	"AVITO", "ALIBABA", "REDDIT",
	"YANDEX", "VK", "OZON", "WILDBERRIES", "SBER", "SBERBANK",
	"MAILRU", "CATEGORY-GOV-RU", "KINOPOISK", "RUTUBE", "2GIS", "DZEN",
	"ROSTELECOM", "MEGAFON",
}

// Public ByteDance / TikTok IPv4 subnets (AS396986, AS138699, AS11983 + TikTok Live/CDN)
// omitted from upstream zkeenip.dat; injected into the IP section in main().
var publicExtraIPs = []string{
	// ByteDance own ASNs (AS396986, AS138699, AS11983) — TTQUIC UDP:443 & mobile APIs
	"71.18.0.0/16", "101.45.0.0/16", "103.136.220.0/22", "130.44.212.0/22",
	"139.177.224.0/19", "147.160.176.0/20", "180.240.234.0/23", "192.64.14.0/23",
	"199.103.24.0/23", "202.52.240.0/21",
	// TikTok Live / Edge / CDN IPv4 blocks resolved outside zkeenip.dat
	"23.90.158.0/24", "43.132.65.0/24", "43.152.140.0/24", "43.152.186.0/24",
	"43.168.74.0/24", "43.168.94.0/23", "43.168.100.0/23", "43.168.141.0/24",
	"43.168.194.0/23", "43.175.146.0/24", "43.175.151.0/24", "43.175.152.0/24",
	"89.127.0.0/24", "138.113.181.0/24", "143.20.90.0/24", "148.153.240.0/24",
	"150.241.198.0/24", "156.251.73.0/24", "162.141.119.0/24", "180.240.134.0/24",
	"193.118.38.0/24",
}

// Single hosts/CIDRs appended to the IP section (bare IP → /32). Personal infra IPs are NOT
// hardcoded — supply them via --extra-ips (e.g. from a GitHub Secret in CI).
var extraIPs = []string{}

// Single hosts/CIDRs appended to the YOUTUBE section (bare IP → /32) — YouTube unlock IPs
// (e.g. a Google Global Cache node of a friendly RU ISP). Same policy as extraIPs: supply
// via --extra-youtube-ips (GitHub Secret in CI), never hardcoded in this public repo.
var extraYouTubeIPs = []string{}

// Additional dlc.dat sections to inject into DOMAINS (by name)
var injectSections = []string{"EHENTAI", "GOOGLE-DEEPMIND", "TIKTOK"}

var dropSections = map[string]bool{
	"BYPASS": true, "CN": true, "RU": true,
}

const (
	sectionDomains = "DOMAINS"
	sectionYouTube = "YOUTUBE"
	sectionIP      = "IP"
	sectionDirect  = "DIRECT"
)

func isYouTube(d *router.Domain) bool {
	v := strings.ToLower(d.Value)
	for _, kw := range youtubeKW {
		if strings.Contains(v, kw) {
			return true
		}
	}
	return false
}

// loadRequiredListFile reads a mandatory domain list (must exist and contain >=1 entry).
func loadRequiredListFile(path string) ([]string, error) {
	b, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("required list %s unreadable: %w", path, err)
	}
	var out []string
	for _, l := range strings.Split(string(b), "\n") {
		if l = strings.TrimSpace(l); l != "" && !strings.HasPrefix(l, "#") {
			out = append(out, l)
		}
	}
	if len(out) == 0 {
		return nil, fmt.Errorf("required list %s is empty", path)
	}
	return out, nil
}

// loadListFile читает простой список домёнов: одна строка = один домен,
// пустые строки и '#'-комментарии пропускаются. Отсутствие файла — не ошибка
// (например, запуск из другого каталога).
func loadListFile(path string) []string {
	b, err := os.ReadFile(path)
	if err != nil {
		if os.IsNotExist(err) {
			return nil
		}
		check(err, "read list "+path)
	}
	var out []string
	for _, l := range strings.Split(string(b), "\n") {
		if l = strings.TrimSpace(l); l != "" && !strings.HasPrefix(l, "#") {
			out = append(out, l)
		}
	}
	return out
}

func main() {
	zkeenURL := flag.String("zkeen-url", "https://github.com/jameszeroX/zkeen-domains/releases/latest/download/zkeen.dat", "zkeen.dat download URL")
	zkeenPath := flag.String("zkeen", "", "Local zkeen.dat (overrides URL)")
	zkeenipURL := flag.String("zkeenip-url", "https://github.com/jameszeroX/zkeen-ip/releases/latest/download/zkeenip.dat", "zkeenip.dat download URL")
	zkeenipPath := flag.String("zkeenip", "", "Local zkeenip.dat (overrides URL)")
	dlcURL := flag.String("dlc-url", "https://github.com/v2fly/domain-list-community/releases/latest/download/dlc.dat", "dlc.dat download URL")
	dlcPath := flag.String("dlc", "", "Local dlc.dat (overrides URL)")
	ehentaiName := flag.String("inject", "", "Comma-separated dlc.dat section names to inject into DOMAINS (overrides defaults)")
	outputDir := flag.String("out", ".", "Output directory")
	extraIPsArg := flag.String("extra-ips", "", "Comma-separated bare IPs/CIDRs to append to the IP section (personal infra — supply via secret, not in source)")
	extraYouTubeIPsArg := flag.String("extra-youtube-ips", "", "Comma-separated bare IPs/CIDRs to append to the YOUTUBE section (YouTube unlock IPs — supply via secret, not in source)")
	extraDomainsArg := flag.String("extra-domains", "", "Comma-separated extra domains to inject into DOMAINS (personal — supply via secret, not in source)")
	extraDirectDomainsArg := flag.String("extra-direct-domains", "", "Comma-separated extra domains to inject into DIRECT (personal — supply via secret, not in source)")
	flag.Parse()
	extraIPs = append(append([]string(nil), publicExtraIPs...), extraIPs...)
	if *extraIPsArg != "" {
		for _, s := range strings.Split(*extraIPsArg, ",") {
			if s = strings.TrimSpace(s); s != "" {
				extraIPs = append(extraIPs, s)
			}
		}
	}
	if *extraYouTubeIPsArg != "" {
		for _, s := range strings.Split(*extraYouTubeIPsArg, ",") {
			if s = strings.TrimSpace(s); s != "" {
				extraYouTubeIPs = append(extraYouTubeIPs, s)
			}
		}
	}
	if *extraDomainsArg != "" {
		for _, s := range strings.Split(*extraDomainsArg, ",") {
			if s = strings.TrimSpace(s); s != "" {
				extraDomains = append(extraDomains, s)
			}
		}
	}
	if *extraDirectDomainsArg != "" {
		for _, s := range strings.Split(*extraDirectDomainsArg, ",") {
			if s = strings.TrimSpace(s); s != "" {
				directDomains = append(directDomains, s)
			}
		}
	}

	// kinopoisk: ротируемые редирект-домены кинопортала (lists/kinopoisk.txt).
	// Файл обновляет бот kinokino-tracker (VM 113 bots): новый домен заменяет старый,
	// push триггерит эту сборку, домены всегда входят в основную секцию DOMAINS.
	kinopoisk, err := loadRequiredListFile("lists/kinopoisk.txt")
	check(err, "load required kinopoisk list")
	fmt.Printf("kinopoisk: %d domain(s) → DOMAINS: %v\n", len(kinopoisk), kinopoisk)
	extraDomains = append(kinopoisk, extraDomains...)

	if directList := loadListFile("lists/direct.txt"); len(directList) > 0 {
		fmt.Printf("direct list: %d domain(s) → DIRECT: %v\n", len(directList), directList)
		directDomains = append(directDomains, directList...)
	}

	// ── Load sources ──
	fmt.Println("=== Loading sources ===")
	zkeenData := loadFile(*zkeenPath, *zkeenURL, "zkeen.dat")
	zkeenipData := loadFile(*zkeenipPath, *zkeenipURL, "zkeenip.dat")
	dlcData := loadFile(*dlcPath, *dlcURL, "dlc.dat")

	zkeen := parseGeoSite(zkeenData, "zkeen.dat")
	zkeenip := parseGeoIP(zkeenipData, "zkeenip.dat")
	dlc := parseGeoSite(dlcData, "dlc.dat")

	// ── Step 0b: Validate raw zkeen.dat sections BEFORE patchZkeen merges them ──
	fmt.Println("\n=== Step 0b: Validate raw zkeen.dat sections ===")
	check(validateRawZkeen(zkeen), "validate raw zkeen.dat sections")
	fmt.Println("  All required raw zkeen.dat sections verified ✓")

	// ── Step 1: zkeen-patched.dat ──
	fmt.Println("\n=== Step 1: zkeen → zkeen-patched ===")
	zkeenPatched := patchZkeen(zkeen)
	writeGeoSite(zkeenPatched, *outputDir+"/zkeen-patched.dat")

	// ── Step 2: geosite-matched.dat (dynamic from zkeenip sections) ──
	fmt.Println("\n=== Step 2: zkeenip sections → geosite-matched ===")
	geositeMatched := buildGeositeMatched(zkeenip, dlc)
	writeGeoSite(geositeMatched, *outputDir+"/geosite-matched.dat")

	// ── Step 2b: Validate individual source contributions BEFORE merging ──
	sections := injectSections
	if *ehentaiName != "" {
		sections = strings.Split(strings.ToUpper(*ehentaiName), ",")
	}
	fmt.Println("\n=== Step 2b: Validate per-source inputs ===")
	check(validateBuildInputs(zkeenPatched, geositeMatched, dlc, sections, directDlcSections), "validate build inputs")
	fmt.Println("  All upstream source contributions and required DLC sections verified ✓")

	// ── Step 3: merge ──
	fmt.Println("\n=== Step 3: merge zkeen-patched + geosite-matched ===")
	merged := mergeGeoSites(zkeenPatched, geositeMatched)

	// ── Step 4: inject extra sections + domains ──
	fmt.Println("\n=== Step 4: inject extra sections + domains ===")
	merged = injectExtra(merged, dlc, sections, extraDomains)

	// ── Step 5: add DIRECT section ──
	fmt.Println("\n=== Step 5: add DIRECT section ===")
	merged = addDirectSection(merged, dlc, directDomains, directDlcSections)

	// ── Step 6: zkeenip-patched.dat ──
	fmt.Println("\n=== Step 6: zkeenip → zkeenip-patched ===")
	zkeenipPatched := patchZkeenip(zkeenip)

	// ── Step 7: Fail-closed output validation (before publishing .dat pair) ──
	fmt.Println("\n=== Step 7: Validate build outputs ===")
	check(validateBuildOutputs(merged, zkeenipPatched, len(extraIPs)), "validate build outputs")
	fmt.Println("  All required sections and minimum rule counts verified ✓")

	writeGeoSite(merged, *outputDir+"/merged.dat")
	writeGeoIP(zkeenipPatched, *outputDir+"/zkeenip-patched.dat")

	fmt.Println("\n=== Done ===")
}

// ── Load / parse helpers ──

func loadFile(localPath, url, name string) []byte {
	var data []byte
	var err error
	if localPath != "" {
		fmt.Printf("  Reading %s from %s\n", name, localPath)
		data, err = os.ReadFile(localPath)
	} else {
		fmt.Printf("  Downloading %s from %s\n", name, url)
		data, err = download(url)
	}
	check(err, "load "+name)
	fmt.Printf("  %s: %d bytes\n", name, len(data))
	return data
}

func parseGeoSite(data []byte, name string) *router.GeoSiteList {
	list := &router.GeoSiteList{}
	check(proto.Unmarshal(data, list), "parse "+name)
	return list
}

func parseGeoIP(data []byte, name string) *router.GeoIPList {
	list := &router.GeoIPList{}
	check(proto.Unmarshal(data, list), "parse "+name)
	return list
}

func writeGeoSite(list *router.GeoSiteList, path string) {
	out, err := proto.Marshal(list)
	check(err, "marshal "+path)
	check(os.WriteFile(path, out, 0644), "write "+path)
	fmt.Printf("  → %s (%d bytes)\n", path, len(out))
	for _, e := range list.Entry {
		fmt.Printf("    %s (%d)\n", e.CountryCode, len(e.Domain))
	}
}

func writeGeoIP(list *router.GeoIPList, path string) {
	out, err := proto.Marshal(list)
	check(err, "marshal "+path)
	check(os.WriteFile(path, out, 0644), "write "+path)
	fmt.Printf("  → %s (%d bytes)\n", path, len(out))
	for _, e := range list.Entry {
		fmt.Printf("    %s (%d CIDRs)\n", e.CountryCode, len(e.Cidr))
	}
}

var signalExactRootDomains = []string{
	"signal.org", "signal.art", "signal.group", "signal.link",
	"signal.me", "signal.tube", "whispersystems.org",
	// Registration / reCAPTCHA (hardcoded in Signal-Android SIGNAL_CAPTCHA_URL);
	// plain:signal used to substring-match this host — must keep an exact root.
	"signalcaptchas.org",
}

// validateRawZkeen checks each mandatory upstream zkeen.dat section BEFORE patchZkeen merges
// DOMAINS + OTHER + POLITIC together, so an empty upstream section cannot be masked by siblings.
func validateRawZkeen(zkeen *router.GeoSiteList) error {
	if zkeen == nil {
		return fmt.Errorf("raw zkeen.dat is nil")
	}
	counts := map[string]int{}
	for _, e := range zkeen.Entry {
		counts[strings.ToUpper(strings.TrimSpace(e.CountryCode))] = len(e.Domain)
	}
	for _, req := range []struct {
		name string
		min  int
	}{
		{"DOMAINS", 100},
		{"OTHER", 100},
		{"POLITIC", 50},
		{sectionYouTube, 1},
	} {
		if counts[req.name] < req.min {
			return fmt.Errorf("raw zkeen.dat section %s too small (%d < %d)", req.name, counts[req.name], req.min)
		}
	}
	return nil
}

// ── Step 1: patch zkeen.dat ──

func patchZkeen(zkeen *router.GeoSiteList) *router.GeoSiteList {
	fmt.Printf("  Input: %d sections\n", len(zkeen.Entry))
	for _, e := range zkeen.Entry {
		fmt.Printf("    %s (%d)\n", e.CountryCode, len(e.Domain))
	}

	var filtered []*router.GeoSite
	for _, e := range zkeen.Entry {
		if !dropSections[strings.ToUpper(e.CountryCode)] {
			filtered = append(filtered, e)
		} else {
			fmt.Printf("    Drop: %s\n", e.CountryCode)
		}
	}

	merged := &router.GeoSite{CountryCode: sectionDomains}
	var rest []*router.GeoSite
	for _, e := range filtered {
		if strings.ToUpper(e.CountryCode) == sectionYouTube {
			rest = append(rest, e)
		} else {
			for _, d := range e.Domain {
				if d.Type == router.Domain_Plain && strings.EqualFold(strings.TrimSpace(d.Value), "signal") {
					fmt.Printf("    Replace overly broad plain:%s with %d exact Signal root domains\n", d.Value, len(signalExactRootDomains))
					for _, sd := range signalExactRootDomains {
						merged.Domain = append(merged.Domain, &router.Domain{
							Type:  router.Domain_RootDomain,
							Value: sd,
						})
					}
					continue
				}
				merged.Domain = append(merged.Domain, d)
			}
		}
	}
	merged.Domain = dedupDomains(merged.Domain)

	fmt.Printf("  Merged into DOMAINS: %d domains\n", len(merged.Domain))
	return &router.GeoSiteList{Entry: append([]*router.GeoSite{merged}, rest...)}
}

// ── Step 2: build geosite-matched from zkeenip sections ──

func buildGeositeMatched(zkeenip *router.GeoIPList, dlc *router.GeoSiteList) *router.GeoSiteList {
	// Preserve zkeenip.Entry order (deterministic) rather than ranging over a
	// map — map iteration order is randomized in Go, which made the collected
	// domain order (and thus the output .dat bytes) differ on every build.
	var sectionOrder []string
	seen := map[string]bool{}
	fmt.Println("  zkeenip.dat sections:")
	for _, e := range zkeenip.Entry {
		name := strings.ToUpper(e.CountryCode)
		fmt.Printf("    %s (%d CIDRs)\n", e.CountryCode, len(e.Cidr))
		if !dropSections[name] && name != sectionYouTube && !seen[name] {
			seen[name] = true
			sectionOrder = append(sectionOrder, name)
		}
	}

	// Build dlc index
	dlcIdx := map[string]*router.GeoSite{}
	for _, e := range dlc.Entry {
		dlcIdx[strings.ToUpper(e.CountryCode)] = e
	}

	// Find matching sections in dlc.dat
	fmt.Println("  Matching dlc.dat sections:")
	var allDomains []*router.Domain
	for _, name := range sectionOrder {
		if section, ok := dlcIdx[name]; ok {
			fmt.Printf("    ✓ %s (%d domains)\n", name, len(section.Domain))
			allDomains = append(allDomains, section.Domain...)
		} else {
			fmt.Printf("    ✗ %s — not found in dlc.dat\n", name)
		}
	}
	fmt.Printf("  Total collected: %d domains\n", len(allDomains))

	domains := &router.GeoSite{CountryCode: sectionDomains}
	youtube := &router.GeoSite{CountryCode: sectionYouTube}
	for _, d := range allDomains {
		if isYouTube(d) {
			youtube.Domain = append(youtube.Domain, d)
		} else {
			domains.Domain = append(domains.Domain, d)
		}
	}
	domains.Domain = dedupDomains(domains.Domain)
	youtube.Domain = dedupDomains(youtube.Domain)

	return &router.GeoSiteList{Entry: []*router.GeoSite{domains, youtube}}
}

// ── Step 3: merge two GeoSiteLists ──

func mergeGeoSites(a, b *router.GeoSiteList) *router.GeoSiteList {
	sections := map[string][]*router.Domain{}
	var order []string
	seen := map[string]bool{}

	for _, e := range a.Entry {
		name := strings.ToUpper(e.CountryCode)
		sections[name] = append(sections[name], e.Domain...)
		if !seen[name] {
			order = append(order, name)
			seen[name] = true
		}
	}
	for _, e := range b.Entry {
		name := strings.ToUpper(e.CountryCode)
		sections[name] = append(sections[name], e.Domain...)
		if !seen[name] {
			order = append(order, name)
			seen[name] = true
		}
	}

	var totalBefore, totalAfter int
	var result []*router.GeoSite
	for _, name := range order {
		before := len(sections[name])
		domains := dedupDomains(sections[name])
		totalBefore += before
		totalAfter += len(domains)
		removed := before - len(domains)
		fmt.Printf("    %s: %d → %d (-%d)\n", name, before, len(domains), removed)
		result = append(result, &router.GeoSite{CountryCode: name, Domain: domains})
	}
	fmt.Printf("  Total: %d → %d (-%d duplicates)\n", totalBefore, totalAfter, totalBefore-totalAfter)
	return &router.GeoSiteList{Entry: result}
}

// ── Step 4: inject extra sections + domains ──

func injectExtra(merged *router.GeoSiteList, dlc *router.GeoSiteList, sectionNames []string, extras []string) *router.GeoSiteList {
	var injected []*router.Domain
	dlcIdx := map[string]*router.GeoSite{}
	for _, e := range dlc.Entry {
		dlcIdx[strings.ToUpper(e.CountryCode)] = e
	}
	for _, name := range sectionNames {
		name = strings.TrimSpace(strings.ToUpper(name))
		if s, ok := dlcIdx[name]; ok {
			injected = append(injected, s.Domain...)
			fmt.Printf("  Injected %s (%d domains)\n", name, len(s.Domain))
		} else {
			fmt.Printf("  %s — not found in dlc.dat\n", name)
		}
	}

	for _, d := range extras {
		injected = append(injected, &router.Domain{
			Type:  router.Domain_RootDomain,
			Value: d,
		})
	}
	if len(extras) > 0 {
		fmt.Printf("  Added: %d extra domain(s)\n", len(extras))
	}

	for _, e := range merged.Entry {
		if strings.ToUpper(e.CountryCode) == sectionDomains {
			before := len(e.Domain)
			e.Domain = append(e.Domain, injected...)
			e.Domain = dedupDomains(e.Domain)
			fmt.Printf("  DOMAINS: %d → %d (-%d duplicates)\n", before, len(e.Domain), before+len(injected)-len(e.Domain))
			break
		}
	}

	fmt.Println("  Cross-section check (exact + suffix subsumption):")
	hasExact := false
	for i := 0; i < len(merged.Entry); i++ {
		for j := i + 1; j < len(merged.Entry); j++ {
			exact, suffix := suffixOverlapCount(merged.Entry[i].Domain, merged.Entry[j].Domain)
			if exact > 0 || suffix > 0 {
				fmt.Printf("    %s ∩ %s = exact:%d, suffix:%d (suffix resolved by Xray rule order)\n",
					merged.Entry[i].CountryCode, merged.Entry[j].CountryCode, exact, suffix)
				if exact > 0 {
					hasExact = true
				}
			}
		}
	}
	if !hasExact {
		fmt.Println("    0 exact overlaps ✓")
	}

	return merged
}

// ── Step 5: add DIRECT section ──

func addDirectSection(merged *router.GeoSiteList, dlc *router.GeoSiteList, domains []string, dlcSections []string) *router.GeoSiteList {
	directSet := make(map[string]bool)
	out := &router.GeoSite{CountryCode: sectionDirect}
	for _, d := range domains {
		d = strings.TrimSpace(strings.ToLower(d))
		if d == "" {
			continue
		}
		directSet[d] = true
		out.Domain = append(out.Domain, &router.Domain{
			Type:  router.Domain_RootDomain,
			Value: d,
		})
	}

	dlcIdx := map[string]*router.GeoSite{}
	if dlc != nil {
		for _, e := range dlc.Entry {
			dlcIdx[strings.ToUpper(strings.TrimSpace(e.CountryCode))] = e
		}
	}

	for _, secName := range dlcSections {
		name := strings.ToUpper(strings.TrimSpace(secName))
		if s, ok := dlcIdx[name]; ok {
			out.Domain = append(out.Domain, s.Domain...)
			for _, d := range s.Domain {
				directSet[strings.ToLower(d.Value)] = true
			}
			fmt.Printf("  DIRECT <- %s (%d domains from dlc.dat)\n", name, len(s.Domain))
		} else {
			fmt.Printf("  ✗ %s — not found in dlc.dat\n", name)
		}
	}

	out.Domain = dedupDomains(out.Domain)

	// Remove direct domains from DOMAINS to prevent routing conflicts
	for _, e := range merged.Entry {
		if strings.ToUpper(e.CountryCode) == sectionDomains {
			var filtered []*router.Domain
			var removed int
			for _, d := range e.Domain {
				if directSet[strings.ToLower(d.Value)] {
					removed++
				} else {
					filtered = append(filtered, d)
				}
			}
			if removed > 0 {
				fmt.Printf("  Removed %d direct domain(s) from DOMAINS\n", removed)
			}
			e.Domain = filtered
			break
		}
	}

	fmt.Printf("  DIRECT: %d domain(s)\n", len(out.Domain))
	merged.Entry = append(merged.Entry, out)
	return merged
}

// ── Step 6: patch zkeenip.dat ──

func patchZkeenip(zkeenip *router.GeoIPList) *router.GeoIPList {
	fmt.Printf("  Input: %d sections\n", len(zkeenip.Entry))

	ip := &router.GeoIP{CountryCode: sectionIP}
	yt := &router.GeoIP{CountryCode: sectionYouTube}
	var v4, v6 int
	for _, e := range zkeenip.Entry {
		code := strings.ToUpper(e.CountryCode)
		if dropSections[code] {
			fmt.Printf("    Drop: %s (%d CIDRs)\n", e.CountryCode, len(e.Cidr))
			continue
		}
		for _, c := range e.Cidr {
			if len(c.Ip) != 4 {
				v6++
				continue
			}
			v4++
			if code == sectionYouTube {
				yt.Cidr = append(yt.Cidr, c)
			} else {
				ip.Cidr = append(ip.Cidr, c)
			}
		}
	}

	for _, ipStr := range extraIPs {
		ip.Cidr = append(ip.Cidr, ipToCIDR(ipStr))
	}
	if len(extraIPs) > 0 {
		fmt.Printf("  Added: %d extra IP(s)\n", len(extraIPs))
	}

	for _, ipStr := range extraYouTubeIPs {
		yt.Cidr = append(yt.Cidr, ipToCIDR(ipStr))
	}
	if len(extraYouTubeIPs) > 0 {
		fmt.Printf("  Added: %d extra YouTube IP(s)\n", len(extraYouTubeIPs))
	}

	ip.Cidr = dedupCIDRs(ip.Cidr)
	yt.Cidr = dedupCIDRs(yt.Cidr)

	fmt.Printf("  IPv4 kept: %d, IPv6 dropped: %d\n", v4, v6)
	fmt.Printf("  IP: %d, YOUTUBE: %d\n", len(ip.Cidr), len(yt.Cidr))
	return &router.GeoIPList{Entry: []*router.GeoIP{ip, yt}}
}

// ── Dedup helpers ──

func domainKey(d *router.Domain) string {
	return strconv.Itoa(int(d.Type)) + ":" + strings.ToLower(d.Value)
}

func dedupDomains(domains []*router.Domain) []*router.Domain {
	seen := map[string]bool{}
	result := make([]*router.Domain, 0, len(domains))
	for _, d := range domains {
		key := domainKey(d)
		if !seen[key] {
			seen[key] = true
			result = append(result, d)
		}
	}
	return result
}

func dedupCIDRs(cidrs []*router.CIDR) []*router.CIDR {
	seen := map[string]bool{}
	result := make([]*router.CIDR, 0, len(cidrs))
	for _, c := range cidrs {
		key := string(c.Ip) + "/" + strconv.Itoa(int(c.Prefix))
		if !seen[key] {
			seen[key] = true
			result = append(result, c)
		}
	}
	return result
}

// ipToCIDR turns a bare IP ("1.2.3.4" → /32) or "ip/prefix" string into a router CIDR.
// IPv4 only — zkeenip-patched/geoip output drops IPv6, and an empty To4() IP would
// make v2ray GeoIPMatcher.Init fail ("invalid IP address") on every consumer.
// Error messages never include the offending value: extra IPs can be GitHub Secrets,
// and a typo in one would otherwise echo it into the public Actions log.
func ipToCIDR(s string) *router.CIDR {
	c, err := parseExtraIP(s)
	check(err, "parse extra IP")
	return c
}

func parseExtraIP(s string) (*router.CIDR, error) {
	s = strings.TrimSpace(s)
	if strings.Contains(s, "/") {
		_, ipnet, err := net.ParseCIDR(s)
		if err != nil {
			return nil, fmt.Errorf("invalid CIDR address (IPv4 host/prefix expected)")
		}
		ip4 := ipnet.IP.To4()
		prefix, bits := ipnet.Mask.Size()
		if ip4 == nil || bits != 32 {
			return nil, fmt.Errorf("IPv6 not supported (geoip is IPv4-only)")
		}
		return &router.CIDR{Ip: ip4, Prefix: uint32(prefix)}, nil
	}
	ip := net.ParseIP(s)
	if ip == nil {
		return nil, fmt.Errorf("invalid IP (IPv4 host or CIDR expected)")
	}
	ip4 := ip.To4()
	if ip4 == nil {
		return nil, fmt.Errorf("IPv6 not supported (geoip is IPv4-only)")
	}
	return &router.CIDR{Ip: ip4, Prefix: 32}, nil
}

func overlapCount(a, b []*router.Domain) int {
	exact, _ := suffixOverlapCount(a, b)
	return exact
}

func isDomainSubsumedByRoot(candidate, root string) bool {
	return len(candidate) > len(root) && strings.HasSuffix(candidate, "."+root)
}

// suffixOverlapCount returns (exactKeyOverlaps, suffixSubsumptionOverlaps) between two
// geosite sections. RootDomain rules (e.g. googleapis.com, mi.com) subsume more-specific
// subdomains (e.g. jnn-pa.googleapis.com, ru-ha.mqtt.io.mi.com) in other sections.
func suffixOverlapCount(a, b []*router.Domain) (int, int) {
	exactSet := map[string]bool{}
	rootsA := map[string]bool{}
	for _, d := range a {
		exactSet[domainKey(d)] = true
		if d.Type == router.Domain_RootDomain {
			rootsA[strings.ToLower(d.Value)] = true
		}
	}
	rootsB := map[string]bool{}
	for _, d := range b {
		if d.Type == router.Domain_RootDomain {
			rootsB[strings.ToLower(d.Value)] = true
		}
	}

	hasRootAncestor := func(val string, roots map[string]bool) bool {
		val = strings.ToLower(val)
		for idx := strings.IndexByte(val, '.'); idx != -1; idx = strings.IndexByte(val, '.') {
			val = val[idx+1:]
			if roots[val] {
				return true
			}
		}
		return false
	}

	exact := 0
	suffix := 0
	for _, d := range b {
		if exactSet[domainKey(d)] {
			exact++
			continue
		}
		if (d.Type == router.Domain_RootDomain || d.Type == router.Domain_Full) && hasRootAncestor(d.Value, rootsA) {
			suffix++
		}
	}
	for _, d := range a {
		if (d.Type == router.Domain_RootDomain || d.Type == router.Domain_Full) && hasRootAncestor(d.Value, rootsB) {
			suffix++
		}
	}
	return exact, suffix
}

// validateBuildInputs enforces per-source minimum contributions and required DLC sections
// BEFORE merging, so an empty zkeen.dat or missing DLC section cannot hide behind another source.
func validateBuildInputs(zkeenPatched, geositeMatched, dlc *router.GeoSiteList, reqInject, reqDirectDlc []string) error {
	countSections := func(list *router.GeoSiteList) map[string]int {
		out := map[string]int{}
		if list == nil {
			return out
		}
		for _, e := range list.Entry {
			out[strings.ToUpper(strings.TrimSpace(e.CountryCode))] = len(e.Domain)
		}
		return out
	}

	zk := countSections(zkeenPatched)
	if zk[sectionDomains] < 100 {
		return fmt.Errorf("zkeen-patched section %s too small (%d < 100)", sectionDomains, zk[sectionDomains])
	}
	if zk[sectionYouTube] < 1 {
		return fmt.Errorf("zkeen-patched section %s is empty", sectionYouTube)
	}

	gm := countSections(geositeMatched)
	if gm[sectionDomains] < 100 {
		return fmt.Errorf("geosite-matched section %s too small (%d < 100)", sectionDomains, gm[sectionDomains])
	}

	dlcCounts := countSections(dlc)
	for _, raw := range reqInject {
		name := strings.ToUpper(strings.TrimSpace(raw))
		if name == "" {
			continue
		}
		if dlcCounts[name] < 1 {
			return fmt.Errorf("dlc.dat missing or empty required inject section %s", name)
		}
	}
	for _, raw := range reqDirectDlc {
		name := strings.ToUpper(strings.TrimSpace(raw))
		if name == "" {
			continue
		}
		if dlcCounts[name] < 1 {
			return fmt.Errorf("dlc.dat missing or empty required DIRECT section %s", name)
		}
	}
	return nil
}

// validateBuildOutputs enforces fail-closed minimums for all required sections so an
// upstream fetch/parse outage or hardcoded extraIPs can never publish an incomplete pair.
func validateBuildOutputs(geosite *router.GeoSiteList, geoip *router.GeoIPList, extraIPCount int) error {
	if geosite == nil {
		return fmt.Errorf("geosite output is nil")
	}
	if geoip == nil {
		return fmt.Errorf("geoip output is nil")
	}
	siteCounts := map[string]int{}
	for _, e := range geosite.Entry {
		siteCounts[strings.ToUpper(e.CountryCode)] = len(e.Domain)
	}
	for _, req := range []struct {
		name string
		min  int
	}{
		{sectionDomains, 100},
		{sectionYouTube, 10},
		{sectionDirect, 50},
	} {
		if siteCounts[req.name] < req.min {
			return fmt.Errorf("geosite section %s too small (%d < %d)", req.name, siteCounts[req.name], req.min)
		}
	}

	ipCounts := map[string]int{}
	for _, e := range geoip.Entry {
		ipCounts[strings.ToUpper(e.CountryCode)] = len(e.Cidr)
	}
	minIP := extraIPCount + 100
	if ipCounts[sectionIP] < minIP {
		return fmt.Errorf("geoip section %s too small (%d < %d; upstream IP list may be empty)", sectionIP, ipCounts[sectionIP], minIP)
	}
	if ipCounts[sectionYouTube] < 1 {
		return fmt.Errorf("geoip section %s is empty", sectionYouTube)
	}
	if ipCounts["RU"] > 0 {
		return fmt.Errorf("geoip section RU must be dropped (got %d CIDRs)", ipCounts["RU"])
	}
	return nil
}

// ── Generic helpers ──

func download(url string) ([]byte, error) {
	client := &http.Client{Timeout: 60 * time.Second}
	var lastErr error
	for attempt := 1; attempt <= 3; attempt++ {
		resp, err := client.Get(url)
		if err != nil {
			lastErr = err
			if attempt < 3 {
				time.Sleep(time.Duration(attempt) * 2 * time.Second)
			}
			continue
		}
		if resp.StatusCode != 200 {
			resp.Body.Close()
			lastErr = fmt.Errorf("HTTP %d: %s", resp.StatusCode, resp.Status)
			if attempt < 3 {
				time.Sleep(time.Duration(attempt) * 2 * time.Second)
			}
			continue
		}
		data, err := io.ReadAll(resp.Body)
		resp.Body.Close()
		if err != nil {
			lastErr = err
			if attempt < 3 {
				time.Sleep(time.Duration(attempt) * 2 * time.Second)
			}
			continue
		}
		return data, nil
	}
	return nil, lastErr
}

func check(err error, msg string) {
	if err != nil {
		fmt.Fprintf(os.Stderr, "error: %s: %v\n", msg, err)
		os.Exit(1)
	}
}
