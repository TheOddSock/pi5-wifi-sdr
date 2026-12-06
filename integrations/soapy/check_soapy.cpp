// SPDX-License-Identifier: GPL-2.0-or-later
//
// Offline check for the pi5wifi SoapySDR module. A synthetic IQFR v1 source
// runs in-process on a loopback TCP port; the module is loaded by path and
// driven through the public SoapySDR API.
//
//   check_soapy <path to the built module>
//
// Checks: discovery only on request or via PI5WIFI_SOAPY_ARGS, fixed frequency and rate, CF32 tone
// orientation and level after conj(iq), CS16 conversion, one OVERFLOW per
// sequence gap, and a stream error when the source closes.

#include <SoapySDR/Device.hpp>
#include <SoapySDR/Formats.hpp>
#include <SoapySDR/Logger.hpp>
#include <SoapySDR/Modules.hpp>

#include <arpa/inet.h>
#include <netinet/in.h>
#include <sys/socket.h>
#include <unistd.h>

#include <cmath>
#include <complex>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <string>
#include <thread>
#include <vector>

namespace {

int failures = 0;

void check(bool ok, const std::string &what)
{
    std::printf("%s  %s\n", ok ? "ok  " : "FAIL", what.c_str());
    if (!ok) ++failures;
}

void put32(std::vector<unsigned char> &b, std::uint32_t v)
{
    for (int k = 0; k < 4; ++k) b.push_back((v >> (8 * k)) & 0xFF);
}

// IQFR v1 data frame with a complex tone; the header layout follows
// tools/frame_protocol.py. The checksum is not computed (the module does not check it).
std::vector<unsigned char> frame(std::uint32_t sequence, double rate, double toneHz, std::uint64_t &n)
{
    std::vector<unsigned char> b;
    const std::uint32_t first = (sequence - 1) * 1024;
    for (std::uint32_t v : {0x49514652u, 1u, 4176u, 1u, sequence, first, 1024u, 0u}) put32(b, v);
    for (int k = 0; k < 4; ++k) put32(b, 0);  // two 64-bit timestamps
    for (std::uint32_t v : {sequence, first, 1024u, 0u, 0u, 0u, 0u, 0u}) put32(b, v);
    for (int k = 0; k < 1024; ++k, ++n) {
        double ph = 2 * M_PI * toneHz * double(n) / rate;
        auto i = std::int16_t(std::lround(0.25 * 32767 * std::cos(ph)));
        auto q = std::int16_t(std::lround(0.25 * 32767 * std::sin(ph)));
        b.push_back(std::uint16_t(i) & 0xFF);
        b.push_back(std::uint16_t(i) >> 8);
        b.push_back(std::uint16_t(q) & 0xFF);
        b.push_back(std::uint16_t(q) >> 8);
    }
    return b;
}

// Serve `frames` frames on one connection, skipping sequence `skip`, then close.
int serve(int listener, int frames, std::uint32_t skip, double rate, double toneHz)
{
    int fd = ::accept(listener, nullptr, nullptr);
    if (fd < 0) return -1;
    std::uint64_t n = 0;
    for (std::uint32_t seq = 1; seq <= std::uint32_t(frames); ++seq) {
        auto f = frame(seq, rate, toneHz, n);
        if (seq == skip) continue;
        if (::send(fd, f.data(), f.size(), 0) != ssize_t(f.size())) break;
    }
    ::close(fd);
    return 0;
}

int listenLoopback(int &port)
{
    int fd = ::socket(AF_INET, SOCK_STREAM, 0);
    sockaddr_in a{};
    a.sin_family = AF_INET;
    a.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    if (::bind(fd, reinterpret_cast<sockaddr *>(&a), sizeof a) != 0 || ::listen(fd, 1) != 0) return -1;
    socklen_t len = sizeof a;
    ::getsockname(fd, reinterpret_cast<sockaddr *>(&a), &len);
    port = ntohs(a.sin_port);
    return fd;
}

}  // namespace

int main(int argc, char **argv)
{
    if (argc != 2) {
        std::fprintf(stderr, "usage: %s <path to the built pi5wifi module>\n", argv[0]);
        return 2;
    }
    SoapySDR::setLogLevel(SOAPY_SDR_ERROR);
    std::string err = SoapySDR::loadModule(argv[1]);
    check(err.empty(), "module loads" + (err.empty() ? std::string() : ": " + err));

    bool listedUnasked = false;
    for (const auto &r : SoapySDR::Device::enumerate(""))
        if (r.count("driver") && r.at("driver") == "pi5wifi") listedUnasked = true;
    check(!listedUnasked, "general enumeration does not list pi5wifi");

    setenv("PI5WIFI_SOAPY_ARGS", "host=10.0.0.9,port=7000,profile=5g2", 1);
    int listed = 0;
    for (const auto &r : SoapySDR::Device::enumerate(""))
        if (r.count("driver") && r.at("driver") == "pi5wifi" && r.at("host") == "10.0.0.9" &&
            r.at("port") == "7000" && r.at("profile") == "5g2")
            ++listed;
    check(listed == 1, "PI5WIFI_SOAPY_ARGS lists one device in general enumeration");
    bool answeredOther = false;
    for (const auto &r : SoapySDR::Device::enumerate("driver=other"))
        if (r.count("driver") && r.at("driver") == "pi5wifi") answeredOther = true;
    check(!answeredOther, "a request for another driver is not answered");
    unsetenv("PI5WIFI_SOAPY_ARGS");

    const double rate = 20e6 / 24;
    const double raw = -50e3;  // conj(iq) should show it at +50 kHz
    int port = 0;
    int listener = listenLoopback(port);
    check(listener >= 0, "synthetic source listening");
    const std::string args = "driver=pi5wifi,host=127.0.0.1,port=" + std::to_string(port) + ",profile=2g4";
    check(SoapySDR::Device::enumerate(args).size() == 1, "enumeration by driver name finds one device");

    SoapySDR::Device *dev = SoapySDR::Device::make(args);
    check(std::abs(dev->getSampleRate(SOAPY_SDR_RX, 0) - rate) < 0.01, "sample rate 833,333.33");
    check(dev->getFrequency(SOAPY_SDR_RX, 0) == 2412e6, "frequency 2,412 MHz");
    dev->setFrequency(SOAPY_SDR_RX, 0, 100e6);
    check(dev->getFrequency(SOAPY_SDR_RX, 0) == 2412e6, "frequency stays fixed after setFrequency");

    // CF32: 40 frames with frame 20 missing.
    std::thread source(serve, listener, 40, 20u, rate, raw);
    SoapySDR::Stream *rx = dev->setupStream(SOAPY_SDR_RX, SOAPY_SDR_CF32);
    check(dev->activateStream(rx) == 0, "stream activates");
    std::vector<std::complex<float>> buf(1000), got;
    int overflows = 0, last = 0;
    for (;;) {
        void *b[] = {buf.data()};
        int flags = 0;
        long long t = 0;
        last = dev->readStream(rx, b, buf.size(), flags, t, 1000000);
        if (last == SOAPY_SDR_OVERFLOW) { ++overflows; continue; }
        if (last <= 0) break;
        got.insert(got.end(), buf.begin(), buf.begin() + last);
    }
    source.join();
    check(got.size() == 39 * 1024, "39 frames of samples delivered (" + std::to_string(got.size()) + ")");
    check(overflows == 1, "one OVERFLOW for one sequence gap (" + std::to_string(overflows) + ")");
    check(last == SOAPY_SDR_STREAM_ERROR, "stream error when the source closes");
    std::complex<double> acc = 0;
    double mag = 0;
    for (size_t k = 1; k < 10 * 1024; ++k) {
        acc += std::complex<double>(got[k]) * std::conj(std::complex<double>(got[k - 1]));
        mag += std::abs(got[k]);
    }
    double toneHz = std::arg(acc) * rate / (2 * M_PI);
    check(std::abs(toneHz - 50e3) < 100, "tone at +50 kHz after conj(iq) (" + std::to_string(toneHz) + ")");
    check(std::abs(mag / (10 * 1024 - 1) - 0.25) < 0.01, "level 0.25 of full scale");
    dev->closeStream(rx);

    // CS16: values pass through with Q negated.
    listener = listenLoopback(port);
    SoapySDR::Device::unmake(dev);
    dev = SoapySDR::Device::make("driver=pi5wifi,host=127.0.0.1,port=" + std::to_string(port) + ",profile=2g4");
    std::thread source2(serve, listener, 2, 0u, rate, raw);
    rx = dev->setupStream(SOAPY_SDR_RX, SOAPY_SDR_CS16);
    dev->activateStream(rx);
    std::vector<std::int16_t> s16(2 * 1024);
    void *b16[] = {s16.data()};
    int flags = 0;
    long long t = 0;
    int n16 = dev->readStream(rx, b16, 1024, flags, t, 1000000);
    double ph = 2 * M_PI * raw * 1 / rate;
    auto ei = std::int16_t(std::lround(0.25 * 32767 * std::cos(ph)));
    auto eq = std::int16_t(-std::lround(0.25 * 32767 * std::sin(ph)));
    check(n16 == 1024 && s16[2] == ei && s16[3] == eq, "CS16 sample passes through with Q negated");
    dev->deactivateStream(rx);
    dev->closeStream(rx);
    source2.join();
    SoapySDR::Device::unmake(dev);

    std::printf("%s\n", failures ? "FAILED" : "all checks passed");
    return failures ? 1 : 0;
}
