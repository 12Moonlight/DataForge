//! Native-only clipboard completion boundary. No menu, IPC, key issuer,
//! or OS clipboard provider is installed by this module.
//!
//! The future trusted adapter must seal the private event/item and exact
//! Owner/foreground identities before entering this boundary. A Tauri menu
//! callback's window argument alone does not identify the event's source.
#![allow(dead_code)]

use secrecy::{ExposeSecret, SecretString};
use std::sync::{Arc, Mutex};
use std::thread::{self, ThreadId};
use std::time::{Duration, Instant};

const WINDOW: Duration = Duration::from_secs(5);
const MAX_PROFILE_BYTES: usize = 1024;

// Opaque, process-local identity. Never a window label, a URL, a port,
// or a peer-supplied handle. No Serialize/Deserialize/Debug.
#[derive(Clone)]
struct Id(Arc<()>);

impl Id {
    fn new() -> Self {
        Self(Arc::new(()))
    }

    fn same(&self, other: &Self) -> bool {
        Arc::ptr_eq(&self.0, &other.0)
    }
}

#[derive(Clone)]
struct Scope {
    // Trusted native display connection lifetime, not DISPLAY text, a
    // renderer identity, or a reusable X11 window/selection number.
    display: Id,
    window: Id,
    document: Id,
    owner: Id,
    listener: Id,
}

impl Scope {
    fn same(&self, other: &Self) -> bool {
        self.display.same(&other.display)
            && self.window.same(&other.window)
            && self.document.same(&other.document)
            && self.owner.same(&other.owner)
            && self.listener.same(&other.listener)
    }
}

// Only a trusted, separately authenticated native implementation may
// produce a foreground scope or execute this write. It must claim the
// private write immediately before a synchronous platform call, never
// schedule another write after claiming. A clipboard backend must separately
// establish a fresh acquisition for this attempt on the enrolled display;
// equality with an older selection owner is not evidence of a new write.
// If the backend cannot meet that contract, refuse. None is installed here.
trait NativeSink: Send + Sync {
    fn foreground_scope(&self) -> Option<Scope>;
    fn write_profile(&self, offered: PlatformWrite<'_>) -> Result<NativeWritten, Unavailable>;
}

struct Unavailable;

struct Gesture {
    interval: Id,
    cutoff: Instant,
}

struct Offer(Id);

// Construct only inside a future authenticated, current Owner transport
// for the exact outstanding offer. Nothing here reads or activates a key.
struct Prepared {
    offer: Offer,
    profile: SecretString,
}

struct Attempt {
    id: Id,
    interval: Id,
    cutoff: Instant,
}

struct InFlight {
    id: Id,
    began: bool,
}

// Keep the backing material in a separate Rust privacy scope: the sink
// cannot access it directly before it crosses the conditional commit point.
mod platform_commit {
    use super::{Attempt, Gate, Id, SecretString};
    use std::marker::PhantomData;
    use std::rc::Rc;

    // The borrow ends at Gate::write; the Rc marker also prevents moving
    // either capability to a worker even within a scoped thread.
    pub(super) struct PlatformWrite<'gate> {
        gate: &'gate Gate,
        attempt: &'gate Attempt,
        profile: &'gate SecretString,
        gui_only: PhantomData<Rc<()>>,
    }

    pub(super) struct StartedWrite<'gate> {
        id: Id,
        profile: &'gate SecretString,
        gui_only: PhantomData<Rc<()>>,
    }

    pub(super) struct NativeWritten(Id);

    impl<'gate> PlatformWrite<'gate> {
        pub(super) fn new(
            gate: &'gate Gate,
            attempt: &'gate Attempt,
            profile: &'gate SecretString,
        ) -> Self {
            Self { gate, attempt, profile, gui_only: PhantomData }
        }

        pub(super) fn begin_native_commit(self) -> Option<StartedWrite<'gate>> {
            if !self.gate.observe_foreground() {
                return None;
            }
            let mut state = self.gate.state.lock().ok()?;
            if !state.current(&self.attempt.interval) || self.gate.clock.now() >= self.attempt.cutoff {
                return None;
            }
            // Linearize authorization to enter the native call against retire().
            // No callback under this mutex. Loss after start may leave clipboard
            // bytes already written; it is not possible to retract that history.
            let active = state.writing.as_mut()?;
            if active.began || !active.id.same(&self.attempt.id) {
                return None;
            }
            active.began = true;
            Some(StartedWrite {
                id: self.attempt.id.clone(),
                profile: self.profile,
                gui_only: PhantomData,
            })
        }

        #[cfg(test)]
        pub(super) fn retire_source_for_fixture(&self) {
            let gate = self.gate;
            std::thread::scope(|scope| scope.spawn(|| gate.retire()).join().unwrap());
        }
    }

    impl StartedWrite<'_> {
        pub(super) fn profile(&self) -> &SecretString {
            self.profile
        }

        // Call only on actual platform success. Dropping the preparation or a
        // failed platform call never creates this private exact observation.
        pub(super) fn succeeded(self) -> NativeWritten {
            NativeWritten(self.id)
        }
    }

    impl NativeWritten {
        pub(super) fn matches(&self, expected: &Id) -> bool {
            self.0.same(expected)
        }
    }
}

use platform_commit::{NativeWritten, PlatformWrite};

// Private, non-cloneable one-time receipt; not a renderer payload or a
// credential grant. Only the exact current Owner could separately activate.
struct WriteReceipt(Id);

enum Clock {
    Native,
    #[cfg(test)]
    Controlled {
        origin: Instant,
        millis: Arc<std::sync::atomic::AtomicU64>,
    },
}

impl Clock {
    fn now(&self) -> Instant {
        match self {
            Self::Native => Instant::now(),
            #[cfg(test)]
            Self::Controlled { origin, millis } => {
                *origin + Duration::from_millis(millis.load(std::sync::atomic::Ordering::Relaxed))
            }
        }
    }
}

#[derive(Default)]
struct State {
    retired: bool,
    focus_event: Option<Id>,
    interval: Option<Id>,
    pending: Option<Attempt>,
    writing: Option<InFlight>,
    written: Option<Attempt>,
}

impl State {
    fn current(&self, interval: &Id) -> bool {
        !self.retired && self.interval.as_ref().is_some_and(|id| id.same(interval))
    }

    fn retire_interval(&mut self) {
        self.focus_event = None;
        self.interval = None;
        self.pending = None;
        self.written = None;
    }
}

struct Gate {
    gui: ThreadId,
    scope: Scope,
    menu_item: Id,
    sink: Arc<dyn NativeSink>,
    clock: Clock,
    state: Mutex<State>,
}

struct Writing<'a>(&'a Gate, Id);

impl Drop for Writing<'_> {
    fn drop(&mut self) {
        if let Ok(mut state) = self.0.state.lock() {
            if state.writing.as_ref().is_some_and(|active| active.id.same(&self.1)) {
                state.writing = None;
            }
        }
    }
}

impl Gate {
    fn on_gui(&self) -> bool {
        thread::current().id() == self.gui
    }

    fn observe_foreground(&self) -> bool {
        if !self.on_gui() {
            return false;
        }
        let Some(now) = self.sink.foreground_scope() else {
            return false;
        };
        if !self.scope.display.same(&now.display) {
            // A positively observed different display seals the old focus
            // interval. Returning to the original display cannot make an
            // old offer/receipt usable; wait for a new native focus event.
            if let Ok(mut state) = self.state.lock() {
                state.retire_interval();
            }
            return false;
        }
        self.scope.same(&now)
    }

    // The enrolled window's trusted native focus signal, not a renderer
    // message. A blur/re-focus (A→B→A) never reopens the old interval.
    fn on_native_focus(&self, active: bool) {
        if !self.on_gui() {
            return;
        }
        let event = Id::new();
        {
            let Ok(mut state) = self.state.lock() else {
                return;
            };
            state.retire_interval();
            if state.retired || !active {
                return;
            }
            state.focus_event = Some(event.clone());
        }
        if !self.observe_foreground() {
            return;
        }
        if let Ok(mut state) = self.state.lock() {
            if !state.retired && state.focus_event.as_ref().is_some_and(|id| id.same(&event)) {
                state.focus_event = None;
                state.interval = Some(event);
            }
        }
    }

    // Trusted permanent loss of the exact window, document, Owner or listener.
    // Can race from a different thread. No callback or OS call under the lock.
    fn retire(&self) {
        if let Ok(mut state) = self.state.lock() {
            state.retired = true;
            state.retire_interval();
        }
    }

    // A future app-owned dedicated menu handler resolves the exact opaque
    // item before this call. Labels/IDs/payload/config cannot mint a gesture.
    fn capture(&self, item: &Id) -> Option<Gesture> {
        let cutoff = self.clock.now().checked_add(WINDOW)?;
        if !self.menu_item.same(item) || !self.on_gui() {
            return None;
        }
        let interval = self.state.lock().ok()?.interval.clone()?;
        if !self.observe_foreground() {
            return None;
        }
        let state = self.state.lock().ok()?;
        if !state.current(&interval) || state.writing.is_some() || self.clock.now() >= cutoff {
            return None;
        }
        Some(Gesture { interval, cutoff })
    }

    fn park(&self, gesture: Gesture) -> Option<Offer> {
        if !self.observe_foreground() {
            return None;
        }
        let mut state = self.state.lock().ok()?;
        let now = self.clock.now();
        if !state.current(&gesture.interval) || now >= gesture.cutoff || state.writing.is_some() {
            return None;
        }
        if state.pending.as_ref().is_some_and(|p| now >= p.cutoff) {
            state.pending = None;
        }
        if state.written.as_ref().is_some_and(|p| now >= p.cutoff) {
            state.written = None;
        }
        if state.pending.is_some() || state.written.is_some() {
            return None;
        }
        let id = Id::new();
        state.pending = Some(Attempt {
            id: id.clone(),
            interval: gesture.interval,
            cutoff: gesture.cutoff,
        });
        Some(Offer(id))
    }

    fn write(&self, prepared: Prepared) -> Option<WriteReceipt> {
        if !self.on_gui() {
            return None;
        }
        let attempt = {
            let mut state = self.state.lock().ok()?;
            if state.writing.is_some()
                || !state.pending.as_ref().is_some_and(|p| p.id.same(&prepared.offer.0))
            {
                return None;
            }
            let attempt = state.pending.take()?;
            state.writing = Some(InFlight { id: attempt.id.clone(), began: false });
            attempt
        };
        let _writing = Writing(self, attempt.id.clone());
        if !(1..=MAX_PROFILE_BYTES).contains(&prepared.profile.expose_secret().len()) {
            return None;
        }
        // Deny already stale dispatch, and independently require the sink to
        // cross begin_native_commit before it can read the guarded profile.
        if !self.observe_foreground() {
            return None;
        }
        {
            let state = self.state.lock().ok()?;
            if !state.current(&attempt.interval) || self.clock.now() >= attempt.cutoff {
                return None;
            }
        }
        let observed = self.sink
            .write_profile(PlatformWrite::new(self, &attempt, &prepared.profile))
            .ok()?;
        if !observed.matches(&attempt.id) || !self.observe_foreground() {
            return None;
        }
        let mut state = self.state.lock().ok()?;
        if !state.current(&attempt.interval) || self.clock.now() >= attempt.cutoff
            || !state.writing.as_ref().is_some_and(|active| active.began && active.id.same(&attempt.id))
        {
            return None;
        }
        let receipt = WriteReceipt(attempt.id.clone());
        state.written = Some(attempt);
        Some(receipt)
    }

    // In actual use only the independent authenticated native transport
    // may consume this historical local observation, as one prerequisite,
    // never as authorization. A stale receipt cannot spend a new slot.
    fn take_receipt(&self, receipt: WriteReceipt) -> bool {
        if !self.observe_foreground() {
            return false;
        }
        let Ok(mut state) = self.state.lock() else {
            return false;
        };
        let Some(attempt) = state.written.as_ref() else {
            return false;
        };
        if !attempt.id.same(&receipt.0) {
            return false;
        }
        let accepted = state.current(&attempt.interval) && self.clock.now() < attempt.cutoff;
        state.written = None;
        accepted
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};

    struct DrySink {
        foreground: Mutex<Option<Scope>>,
        writes: AtomicUsize,
        refuse: AtomicBool,
        retire_before_commit: AtomicBool,
        lose_foreground_on_write: AtomicBool,
        replace_display_before_commit: AtomicBool,
        replace_display_on_write: AtomicBool,
        advance_clock_on_write: AtomicU64,
        clock: Arc<AtomicU64>,
    }

    impl DrySink {
        fn replace_display(&self) {
            self.foreground.lock().unwrap().as_mut().unwrap().display = Id::new();
        }
    }

    impl NativeSink for DrySink {
        fn foreground_scope(&self) -> Option<Scope> {
            self.foreground.lock().ok()?.clone()
        }

        fn write_profile(&self, offered: PlatformWrite<'_>) -> Result<NativeWritten, Unavailable> {
            if self.retire_before_commit.load(Ordering::Relaxed) {
                offered.retire_source_for_fixture();
            }
            if self.replace_display_before_commit.load(Ordering::Relaxed) {
                self.replace_display();
            }
            let started = offered.begin_native_commit().ok_or(Unavailable)?;
            assert!(!started.profile().expose_secret().is_empty());
            self.writes.fetch_add(1, Ordering::Relaxed);
            if self.replace_display_on_write.load(Ordering::Relaxed) {
                self.replace_display();
            }
            let advanced = self.advance_clock_on_write.load(Ordering::Relaxed);
            if advanced != 0 {
                self.clock.store(advanced, Ordering::Relaxed);
            }
            if self.lose_foreground_on_write.load(Ordering::Relaxed) {
                *self.foreground.lock().unwrap() = None;
            }
            if self.refuse.load(Ordering::Relaxed) {
                return Err(Unavailable);
            }
            Ok(started.succeeded())
        }
    }

    fn fixture() -> (Gate, Arc<DrySink>) {
        let scope = Scope {
            display: Id::new(),
            window: Id::new(),
            document: Id::new(),
            owner: Id::new(),
            listener: Id::new(),
        };
        let clock = Arc::new(AtomicU64::new(0));
        let sink = Arc::new(DrySink {
            foreground: Mutex::new(Some(scope.clone())),
            writes: AtomicUsize::new(0),
            refuse: AtomicBool::new(false),
            retire_before_commit: AtomicBool::new(false),
            lose_foreground_on_write: AtomicBool::new(false),
            replace_display_before_commit: AtomicBool::new(false),
            replace_display_on_write: AtomicBool::new(false),
            advance_clock_on_write: AtomicU64::new(0),
            clock: clock.clone(),
        });
        let gate = Gate {
            gui: thread::current().id(),
            scope,
            menu_item: Id::new(),
            sink: sink.clone(),
            clock: Clock::Controlled { origin: Instant::now(), millis: clock },
            state: Mutex::default(),
        };
        (gate, sink)
    }

    fn prepare(offer: Offer) -> Prepared {
        Prepared { offer, profile: SecretString::from(String::from("synthetic fixture text")) }
    }

    fn gesture(gate: &Gate) -> Gesture {
        gate.capture(&gate.menu_item).unwrap()
    }

    fn park(gate: &Gate) -> Offer {
        gate.park(gesture(gate)).unwrap()
    }

    fn at(gate: &Gate, value: u64) {
        let Clock::Controlled { millis, .. } = &gate.clock else {
            panic!("not a controlled clock");
        };
        millis.store(value, Ordering::Relaxed);
    }

    #[test]
    fn native_focus_and_exact_menu_item_are_required() {
        let (gate, sink) = fixture();
        assert!(gate.capture(&gate.menu_item).is_none());
        gate.on_native_focus(true);
        assert!(gate.capture(&Id::new()).is_none());
        *sink.foreground.lock().unwrap() = None;
        assert!(gate.capture(&gate.menu_item).is_none());
        assert_eq!(sink.writes.load(Ordering::Relaxed), 0);
    }

    #[test]
    fn same_window_refocus_does_not_reopen_the_old_interval() {
        let (gate, sink) = fixture();
        gate.on_native_focus(true);
        let old_press = gesture(&gate);
        let old_offer = park(&gate);
        gate.on_native_focus(false);
        gate.on_native_focus(true);
        assert!(gate.park(old_press).is_none());
        assert!(gate.write(prepare(old_offer)).is_none());
        assert_eq!(sink.writes.load(Ordering::Relaxed), 0);
        assert!(gate.park(gesture(&gate)).is_some());
    }

    #[test]
    fn each_replaced_window_document_owner_listener_or_display_blocks_the_write() {
        for changed in 0..5 {
            let (gate, sink) = fixture();
            gate.on_native_focus(true);
            let offer = park(&gate);
            let mut replacement = gate.scope.clone();
            match changed {
                0 => replacement.window = Id::new(),
                1 => replacement.document = Id::new(),
                2 => replacement.owner = Id::new(),
                3 => replacement.listener = Id::new(),
                _ => replacement.display = Id::new(),
            }
            *sink.foreground.lock().unwrap() = Some(replacement);
            assert!(gate.write(prepare(offer)).is_none());
            assert_eq!(sink.writes.load(Ordering::Relaxed), 0);
        }
    }

    #[test]
    fn foreign_offer_leaves_the_original_pending() {
        let (gate, sink) = fixture();
        let (other, _) = fixture();
        gate.on_native_focus(true);
        other.on_native_focus(true);
        let original = park(&gate);
        assert!(gate.write(prepare(park(&other))).is_none());
        assert_eq!(sink.writes.load(Ordering::Relaxed), 0);
        assert!(gate.write(prepare(original)).is_some());
        assert_eq!(sink.writes.load(Ordering::Relaxed), 1);
    }

    #[test]
    fn original_cutoff_is_not_restarted_when_offer_is_parked() {
        let (gate, sink) = fixture();
        gate.on_native_focus(true);
        let original = gesture(&gate);
        at(&gate, 4_999);
        let offer = gate.park(original).unwrap();
        at(&gate, 5_000);
        assert!(gate.write(prepare(offer)).is_none());
        assert_eq!(sink.writes.load(Ordering::Relaxed), 0);
    }

    #[test]
    fn non_gui_submission_or_oversized_payload_never_reaches_native_sink() {
        let (gate, sink) = fixture();
        gate.on_native_focus(true);
        let original = park(&gate);
        let foreign = Offer(original.0.clone());
        std::thread::scope(|scope| {
            assert!(scope.spawn(|| gate.write(prepare(foreign)).is_none()).join().unwrap());
        });
        let oversized = SecretString::from("x".repeat(MAX_PROFILE_BYTES + 1));
        assert!(gate.write(Prepared { offer: original, profile: oversized }).is_none());
        assert_eq!(sink.writes.load(Ordering::Relaxed), 0);
    }

    #[test]
    fn receipt_from_old_focus_interval_cannot_spend_new_receipt() {
        let (gate, sink) = fixture();
        gate.on_native_focus(true);
        let earlier = gate.write(prepare(park(&gate))).unwrap();
        gate.on_native_focus(false);
        gate.on_native_focus(true);
        let current = gate.write(prepare(park(&gate))).unwrap();
        assert!(!gate.take_receipt(earlier));
        assert!(gate.take_receipt(current));
        assert_eq!(sink.writes.load(Ordering::Relaxed), 2);
    }

    #[test]
    fn source_retired_after_dispatch_but_before_commit_never_returns_profile() {
        let (gate, sink) = fixture();
        gate.on_native_focus(true);
        sink.retire_before_commit.store(true, Ordering::Relaxed);
        assert!(gate.write(prepare(park(&gate))).is_none());
        assert_eq!(sink.writes.load(Ordering::Relaxed), 0);
        gate.on_native_focus(true);
        assert!(gate.capture(&gate.menu_item).is_none());
    }

    #[test]
    fn native_refusal_or_post_write_foreground_loss_never_yields_receipt() {
        for retired in [false, true] {
            let (gate, sink) = fixture();
            gate.on_native_focus(true);
            sink.refuse.store(!retired, Ordering::Relaxed);
            sink.lose_foreground_on_write.store(retired, Ordering::Relaxed);
            assert!(gate.write(prepare(park(&gate))).is_none());
            assert_eq!(sink.writes.load(Ordering::Relaxed), 1);
        }
    }

    #[test]
    fn display_change_during_native_dispatch_never_yields_a_receipt() {
        for after_start in [false, true] {
            let (gate, sink) = fixture();
            gate.on_native_focus(true);
            let offer = park(&gate);
            sink.replace_display_before_commit.store(!after_start, Ordering::Relaxed);
            sink.replace_display_on_write.store(after_start, Ordering::Relaxed);
            assert!(gate.write(prepare(offer)).is_none());
            assert_eq!(sink.writes.load(Ordering::Relaxed), if after_start { 1 } else { 0 });
        }
    }

    #[test]
    fn return_to_original_display_does_not_restore_its_old_receipt() {
        let (gate, sink) = fixture();
        gate.on_native_focus(true);
        let receipt = gate.write(prepare(park(&gate))).unwrap();
        sink.replace_display();
        assert!(gate.capture(&gate.menu_item).is_none());
        *sink.foreground.lock().unwrap() = Some(gate.scope.clone());
        assert!(!gate.take_receipt(receipt));
        assert!(gate.capture(&gate.menu_item).is_none());
        gate.on_native_focus(true);
        let fresh = gate.write(prepare(park(&gate))).unwrap();
        assert!(gate.take_receipt(fresh));
    }

    #[test]
    fn simulated_backend_reply_at_exact_original_deadline_is_not_a_receipt() {
        for completion_millis in [4_999, 5_000] {
            let (gate, sink) = fixture();
            gate.on_native_focus(true);
            let offer = park(&gate);
            sink.advance_clock_on_write.store(completion_millis, Ordering::Relaxed);
            let receipt = gate.write(prepare(offer));
            assert_eq!(sink.writes.load(Ordering::Relaxed), 1);
            if completion_millis < 5_000 {
                assert!(gate.take_receipt(receipt.expect("pre-cutoff fixture receipt")));
            } else {
                assert!(receipt.is_none());
            }
        }
    }

    #[test]
    fn local_receipt_is_one_use_and_does_not_survive_retirement_or_cutoff() {
        for end in 0..3 {
            let (gate, sink) = fixture();
            gate.on_native_focus(true);
            let receipt = gate.write(prepare(park(&gate))).unwrap();
            let duplicate = WriteReceipt(receipt.0.clone());
            match end {
                1 => std::thread::scope(|scope| scope.spawn(|| gate.retire()).join().unwrap()),
                2 => at(&gate, 5_000),
                _ => (),
            }
            assert_eq!(gate.take_receipt(receipt), end == 0);
            assert!(!gate.take_receipt(duplicate));
            assert_eq!(sink.writes.load(Ordering::Relaxed), 1);
        }
    }
}
