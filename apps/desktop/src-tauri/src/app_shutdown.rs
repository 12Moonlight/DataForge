//! One desktop cleanup for all ordinary CloseRequested and ExitRequested events.
//! The deadline bounds the graceful wait, not the duration of OS termination.
use std::sync::{
    atomic::{AtomicU8, Ordering},
    mpsc, Arc,
};
use std::thread;
use std::time::{Duration, Instant};

const OPEN: u8 = 0;
const CLEANING: u8 = 1;
const RELEASED: u8 = 2;

#[derive(Default)]
pub(super) struct Gate(AtomicU8);

pub(super) struct Ticket {
    gate: Arc<Gate>,
    deadline: Instant,
    code: i32,
}

impl Gate {
    /// Defer repeated exit requests while the first cleanup is in progress.
    /// After termination returns, allow the final app.exit event through.
    pub(super) fn request(
        self: &Arc<Self>,
        code: i32,
        budget: Duration,
        prevent_exit: impl FnOnce(),
    ) -> Option<Ticket> {
        let deadline = Instant::now() + budget;
        let first = self
            .0
            .compare_exchange(OPEN, CLEANING, Ordering::SeqCst, Ordering::SeqCst);
        if first == Err(RELEASED) {
            return None;
        }
        prevent_exit();
        first.ok().map(|_| Ticket {
            gate: Arc::clone(self),
            deadline,
            code,
        })
    }
}

impl Ticket {
    pub(super) fn schedule(
        self,
        cleanup: impl FnOnce(Instant) + Send + 'static,
        terminate: impl FnOnce() + Send + 'static,
        exit: impl FnOnce(i32) + Send + 'static,
    ) {
        let Self {
            gate,
            deadline,
            code,
        } = self;
        let (done, receiver) = mpsc::channel();
        thread::spawn(move || {
            cleanup(deadline);
            let _ = done.send(());
        });
        thread::spawn(move || {
            let _ = receiver.recv_timeout(deadline.saturating_duration_since(Instant::now()));
            terminate();
            gate.0.store(RELEASED, Ordering::SeqCst);
            exit(code);
        });
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn repeated_requests_stay_deferred_through_termination_and_preserve_first_code() {
        let gate = Arc::new(Gate::default());
        let mut prevented = 0;
        let wait = Duration::from_secs(3);
        let ticket = gate.request(7, wait, || prevented += 1).unwrap();
        let deadline = ticket.deadline;
        assert!(gate.request(0, wait, || prevented += 1).is_none());

        let (seen, observed) = mpsc::channel();
        let (release, held) = mpsc::channel();
        let (enter, forcing) = mpsc::channel();
        let (finish, result) = mpsc::channel();
        let exiting = Arc::clone(&gate);
        ticket.schedule(
            move |cutoff| seen.send(cutoff).unwrap(),
            move || {
                enter.send(()).unwrap();
                held.recv_timeout(wait).unwrap();
            },
            move |code| {
                // Simulate the ExitRequested emitted by app.exit itself.
                let mut blocked = false;
                let duplicate = exiting.request(code, wait, || blocked = true);
                finish.send((code, blocked, duplicate.is_some())).unwrap();
            },
        );
        assert_eq!(observed.recv_timeout(wait).unwrap(), deadline);
        forcing.recv_timeout(wait).unwrap();
        assert!(gate.request(9, wait, || prevented += 1).is_none());
        assert_eq!(prevented, 3);
        release.send(()).unwrap();
        assert_eq!(result.recv_timeout(wait).unwrap(), (7, false, false));
    }

    #[test]
    fn expired_budget_does_not_wait_for_or_restart_stalled_cleanup() {
        let gate = Arc::new(Gate::default());
        let ticket = gate.request(0, Duration::ZERO, || {}).unwrap();
        let wait = Duration::from_secs(3);
        let (release, blocked) = mpsc::channel();
        let (started, observed) = mpsc::channel();
        let (terminated, forcing) = mpsc::channel();
        let (finish, result) = mpsc::channel();
        ticket.schedule(
            move |cutoff| {
                started.send(cutoff <= Instant::now()).unwrap();
                let _ = blocked.recv_timeout(wait);
            },
            move || terminated.send(()).unwrap(),
            move |code| finish.send(code).unwrap(),
        );
        assert!(observed.recv_timeout(wait).unwrap());
        forcing.recv_timeout(wait).unwrap();
        assert_eq!(result.recv_timeout(wait).unwrap(), 0);
        release.send(()).unwrap();
        assert!(gate.request(0, wait, || panic!("exit loop")).is_none());
    }
}
