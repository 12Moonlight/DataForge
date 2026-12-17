//! Conservative Linux monotonic time data for the original native offer.
//! Neither a clock match nor a nanosecond value can authenticate a peer,
//! renew the native deadline, release the Owner hold or publish Ready.
use super::{LoaderOffer, Reply, UNAVAILABLE};
use super::super::LeaseLoss;
use super::super::super::LeaseFence;
use std::fs::File;
use std::mem::MaybeUninit;
use std::os::fd::AsRawFd;
use std::os::unix::fs::MetadataExt;
use std::sync::{atomic::{AtomicBool, Ordering}, Arc, Weak};
use std::time::{Duration, Instant};

const NSFS_MAGIC: libc::c_long = 0x6e73_6673;
const NANOSECONDS_PER_SECOND: u64 = 1_000_000_000;

/// Opaque host-local clock observation; the future authenticated handoff
/// must bind these time data to its own exact session and nonce.
pub(in super::super) struct HookDeadline {
    clock: ClockProjection,
    source: ExactClockOffer,
}

struct ClockProjection {
    original_cap: Instant,
    absolute_ns: u64,
    namespace: File,
    namespace_id: (u64, u64),
}

struct ExactClockOffer {
    loss: Weak<LeaseLoss>,
    fence: Weak<LeaseFence>,
    taken: Arc<AtomicBool>,
}

impl ExactClockOffer {
    fn current(&self, cutoff: Instant, require_transferred: bool) -> Reply<()> {
        if self.taken.load(Ordering::SeqCst) != require_transferred || Instant::now() >= cutoff {
            return Err(UNAVAILABLE);
        }
        let source = self.loss.upgrade().ok_or(UNAVAILABLE)?;
        let state = source.0.try_lock().map_err(|_| UNAVAILABLE)?;
        if state.lost || !state.armed.as_ref().is_some_and(|exact| exact.fence.ptr_eq(&self.fence)) {
            return Err(UNAVAILABLE);
        }
        drop(state);
        drop(source);
        if self.loss.strong_count() == 0 || !self.fence.upgrade().is_some_and(|f| f.live())
            || self.taken.load(Ordering::SeqCst) != require_transferred || Instant::now() >= cutoff
        {
            return Err(UNAVAILABLE);
        }
        Ok(())
    }
}

impl HookDeadline {
    /// Use only after a separate approved creator attestation has bound the
    /// actual peer and yielded its owned time-namespace descriptor. Equality
    /// here is a clock-domain predicate, never peer or Owner authority.
    pub(in super::super) fn for_observed_peer_clock(&self, peer_time_namespace: &File) -> Reply<u64> {
        // "taken" only means this offer's exact reader moved; it is not ACK
        // or proof of peer identity. The independently approved peer and
        // the original non-lost source must still both be current.
        self.source.current(self.clock.original_cap, true)?;
        let available = self.clock.for_namespace(peer_time_namespace)?;
        self.source.current(self.clock.original_cap, true)?;
        Ok(available)
    }
}

impl ClockProjection {
    fn for_namespace(&self, peer_time_namespace: &File) -> Reply<u64> {
        if Instant::now() >= self.original_cap
            || namespace_id(&self.namespace)? != self.namespace_id
            || namespace_id(peer_time_namespace)? != self.namespace_id
            || namespace_id(&own_time_namespace()?)? != self.namespace_id
            || monotonic_ns()? >= self.absolute_ns
            || Instant::now() >= self.original_cap
        {
            return Err(UNAVAILABLE);
        }
        Ok(self.absolute_ns)
    }
}

pub(super) fn capture(offer: &LoaderOffer, original_cap: Instant) -> Reply<HookDeadline> {
    let source = ExactClockOffer {
        loss: offer.loss.clone(), fence: offer.challenge.fence.clone(), taken: Arc::clone(&offer.taken),
    };
    source.current(original_cap, false)?;
    let clock = capture_clock(original_cap)?;
    source.current(original_cap, false)?;
    Ok(HookDeadline { clock, source })
}

fn capture_clock(original_cap: Instant) -> Reply<ClockProjection> {
    if Instant::now() >= original_cap { return Err(UNAVAILABLE); }
    let namespace = own_time_namespace()?;
    let pinned = namespace_id(&namespace)?;
    // Rust Instant uses Linux CLOCK_MONOTONIC here. Reading the kernel
    // clock first and adding only the remaining duration after Instant::now
    // charges the inter-sample delay to the caller, never adding grace.
    let earliest = monotonic_ns()?;
    let now = Instant::now();
    let latest = monotonic_ns()?;
    let remaining = original_cap.checked_duration_since(now).ok_or(UNAVAILABLE)?;
    let absolute_ns = project(earliest, latest, remaining)?;
    if namespace_id(&own_time_namespace()?)? != pinned || monotonic_ns()? >= absolute_ns
        || Instant::now() >= original_cap
    {
        return Err(UNAVAILABLE);
    }
    Ok(ClockProjection { original_cap, absolute_ns, namespace, namespace_id: pinned })
}

fn project(earliest: u64, latest: u64, remaining: Duration) -> Reply<u64> {
    let nanos = u64::try_from(remaining.as_nanos()).map_err(|_| UNAVAILABLE)?;
    if latest < earliest || nanos == 0 { return Err(UNAVAILABLE); }
    let absolute = earliest.checked_add(nanos).ok_or(UNAVAILABLE)?;
    if latest >= absolute { return Err(UNAVAILABLE); }
    Ok(absolute)
}

fn own_time_namespace() -> Reply<File> {
    // No fallback clock when CONFIG_TIME_NS or a visible proc namespace is
    // absent, and never substitute an environment/argv boot or time label.
    File::open("/proc/self/ns/time").map_err(|_| UNAVAILABLE)
}

fn namespace_id(file: &File) -> Reply<(u64, u64)> {
    let mut info = MaybeUninit::<libc::statfs>::uninit();
    // SAFETY: fstatfs initializes the provided result on success.
    if unsafe { libc::fstatfs(file.as_raw_fd(), info.as_mut_ptr()) } != 0
        || unsafe { info.assume_init() }.f_type != NSFS_MAGIC
    {
        return Err(UNAVAILABLE);
    }
    let stat = file.metadata().map_err(|_| UNAVAILABLE)?;
    Ok((stat.dev(), stat.ino()))
}

fn monotonic_ns() -> Reply<u64> {
    let mut out = MaybeUninit::<libc::timespec>::uninit();
    // SAFETY: a correctly sized writable timespec is used on success only.
    if unsafe { libc::clock_gettime(libc::CLOCK_MONOTONIC, out.as_mut_ptr()) } != 0 {
        return Err(UNAVAILABLE);
    }
    let out = unsafe { out.assume_init() };
    let seconds = u64::try_from(out.tv_sec).map_err(|_| UNAVAILABLE)?;
    let nanos = u64::try_from(out.tv_nsec).map_err(|_| UNAVAILABLE)?;
    if nanos >= NANOSECONDS_PER_SECOND { return Err(UNAVAILABLE); }
    seconds.checked_mul(NANOSECONDS_PER_SECOND).and_then(|n| n.checked_add(nanos))
        .ok_or(UNAVAILABLE)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn earlier_kernel_sample_charges_pairing_delay_and_refuses_exact_cutoff() {
        assert_eq!(project(1000, 1030, Duration::from_nanos(100)), Ok(1100));
        assert_eq!(project(1000, 1100, Duration::from_nanos(100)), Err(UNAVAILABLE));
        assert_eq!(project(1000, 1101, Duration::from_nanos(100)), Err(UNAVAILABLE));
        assert_eq!(project(1000, 999, Duration::from_nanos(100)), Err(UNAVAILABLE));
        assert_eq!(project(1000, 1000, Duration::ZERO), Err(UNAVAILABLE));
        assert_eq!(project(u64::MAX, u64::MAX, Duration::from_nanos(1)), Err(UNAVAILABLE));
    }

    #[test]
    fn foreign_namespace_type_cannot_match_and_no_namespace_is_fail_closed() {
        let cap = Instant::now() + Duration::from_secs(30);
        let ordinary = File::open("/dev/null").unwrap();
        assert_eq!(namespace_id(&ordinary), Err(UNAVAILABLE));
        if let Ok(this_clock) = own_time_namespace() {
            let sample = capture_clock(cap).ok().expect("visible Linux time namespace and live native cap");
            assert_eq!(sample.for_namespace(&ordinary), Err(UNAVAILABLE));
            assert!(sample.for_namespace(&this_clock).is_ok());
            assert!(sample.absolute_ns > monotonic_ns().unwrap());
        } else {
            assert!(matches!(capture_clock(cap), Err(UNAVAILABLE)));
            eprintln!("Required Linux time namespace unavailable: refusal only");
        }
        assert!(matches!(capture_clock(Instant::now()), Err(UNAVAILABLE)));
    }
}
