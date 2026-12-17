//! Default-off descriptor handoff, not a transport launcher or peer authenticator.
//! The future native bootstrap must independently authenticate the original Owner
//! loop and attest its exact, successfully armed Python reader. No production
//! issuer exists here for the verified arm; queued bytes and booleans don't count.

use super::*;
use std::os::fd::OwnedFd;
use std::sync::atomic::AtomicBool;

#[cfg(all(target_os = "linux", target_arch = "x86_64"))]
#[path = "local_chat_v11_offer_transport.rs"]
pub(crate) mod offer_transport;
#[cfg(all(target_os = "linux", target_arch = "x86_64"))]
#[path = "local_chat_v11_hook_clock.rs"]
pub(super) mod hook_clock;

// This fixture needs a real disposable Linux display, never the default runner.
#[cfg(all(test, target_os = "linux", target_arch = "x86_64"))]
#[path = "local_chat_v11_wry_qa.rs"]
mod wry_qa;

struct LoaderNonce;

/// Native-local scope paired with the offered descriptor. It is not a receipt
/// from the original Owner loop and does not authorize attach or Ready.
#[derive(Clone)]
pub(crate) struct LoaderChallenge {
    nonce: Arc<LoaderNonce>,
    fence: Weak<LeaseFence>,
}

impl LoaderChallenge {
    /// Native-local callback for the original reader's retirement. Close the
    /// fence and purge its bounded mailbox before the caller wakes its
    /// supervisor; the internal mailbox lock is independent of presentation.
    /// No Registry, UI, writer, worker or Python call. The authentic bootstrap
    /// must still schedule full loss cleanup. This does not claim EOF or Stop.
    pub(crate) fn seal_retired(&self) {
        if let Some(fence) = self.fence.upgrade() {
            fence.close();
        }
    }
}

/// An opaque result from a trusted host that has already correlated and armed
/// the exact received reader on its original Owner loop. No public mint or wire
/// deserialization. Only the fixture below issues a test witness.
pub(crate) struct VerifiedLoaderArm(LoaderChallenge);

/// Linear native handoff to the trusted host adapter. Only LoaderGate can
/// create this, after obtaining the exact one-time read descriptor. This
/// moves no writer and grants no way to mint VerifiedLoaderArm.
pub(crate) struct LoaderOffer {
    reader: OwnedFd,
    challenge: LoaderChallenge,
    loss: Weak<LeaseLoss>,
    arm_by: Instant,
    proof_by: Instant,
    taken: Arc<AtomicBool>,
}

impl LoaderOffer {
    /// Capture only a conservative clock projection for this exact live offer.
    /// The installed admission may shorten, but cannot replace, its original
    /// native arm/proof bounds. No reader, source authority or Ready is issued.
    #[cfg(all(target_os = "linux", target_arch = "x86_64"))]
    pub(super) fn capture_frozen_hook_clock(
        &self, installed_bound: Instant,
    ) -> Reply<hook_clock::HookDeadline> {
        let cutoff = self.arm_by.min(self.proof_by).min(installed_bound);
        hook_clock::capture(self, cutoff)
    }

    /// A transport must move this exact reader to the original Owner loop.
    /// These are the immutable native cutoffs, not relative time allowances.
    /// Consuming the offer says nothing about delivery, peer identity, or arm.
    pub(crate) fn into_parts(self) -> Reply<(OwnedFd, LoaderChallenge, Instant, Instant)> {
        if Instant::now() >= self.arm_by || self.loss.strong_count() == 0
            || !self.challenge.fence.upgrade().is_some_and(|fence| fence.live())
        {
            return Err(UNAVAILABLE);
        }
        self.taken.store(true, Ordering::SeqCst);
        Ok((self.reader, self.challenge, self.arm_by, self.proof_by))
    }
}

pub(super) struct LoaderGate {
    source: Arc<ExactNativeSource>,
    fence: Arc<LeaseFence>,
    loss: Weak<LeaseLoss>,
    challenge: LoaderChallenge,
    accepted: AtomicBool,
}

struct FailedHandoff<'a>(Option<&'a LoaderGate>);

impl Drop for FailedHandoff<'_> {
    fn drop(&mut self) {
        if let Some(gate) = self.0.take() {
            gate.revoke();
        }
    }
}

impl LoaderGate {
    pub(super) fn new(
        source: Arc<ExactNativeSource>, fence: Arc<LeaseFence>, loss: Weak<LeaseLoss>,
    ) -> Self {
        let challenge = LoaderChallenge {
            nonce: Arc::new(LoaderNonce),
            fence: Arc::downgrade(&fence),
        };
        Self { source, fence, loss, challenge, accepted: AtomicBool::new(false) }
    }

    #[cfg(test)]
    fn challenge(&self) -> LoaderChallenge {
        self.challenge.clone()
    }

    pub(super) fn revoke(&self) {
        if let Some(loss) = self.loss.upgrade() {
            loss.invalidate();
        }
    }

    fn can_handoff(&self) -> bool {
        self.loss.strong_count() != 0 && self.fence.live()
    }

    pub(super) fn eligible(&self) -> bool {
        self.accepted.load(Ordering::SeqCst) && self.can_handoff()
    }

    /// Both cutoffs come from the same trusted caller, before the reader moves.
    /// Start the outer watch first so arm cannot leave an unguarded gap.
    pub(super) fn handoff_to_host(
        &self,
        arm_by: Instant,
        proof_by: Instant,
        loader: Option<impl FnOnce(LoaderOffer) -> Result<VerifiedLoaderArm, ()>>,
    ) -> Reply<bootstrap::StageDeadline> {
        if proof_by <= arm_by {
            return Err(UNAVAILABLE);
        }
        let proof = bootstrap::StageDeadline::start(proof_by, self.loss.clone())?;
        self.invoke_offer(arm_by, proof_by, loader)?;
        Ok(proof)
    }

    // Keep preexisting test fixtures on the same production gate without
    // making the detached descriptor callback available to production code.
    #[cfg(test)]
    pub(super) fn handoff(
        &self,
        arm_by: Instant,
        proof_by: Instant,
        loader: Option<impl FnOnce(OwnedFd) -> Result<VerifiedLoaderArm, ()>>,
    ) -> Reply<bootstrap::StageDeadline> {
        self.handoff_to_host(arm_by, proof_by, loader.map(Self::adapt_fixture))
    }

    #[cfg(test)]
    fn invoke(
        &self,
        arm_by: Instant,
        loader: Option<impl FnOnce(OwnedFd) -> Result<VerifiedLoaderArm, ()>>,
    ) -> Reply<()> {
        self.invoke_offer(arm_by, arm_by, loader.map(Self::adapt_fixture))
    }

    #[cfg(test)]
    fn adapt_fixture(
        loader: impl FnOnce(OwnedFd) -> Result<VerifiedLoaderArm, ()>,
    ) -> impl FnOnce(LoaderOffer) -> Result<VerifiedLoaderArm, ()> {
        move |offer| {
            let (reader, _, _, _) = offer.into_parts().map_err(|_| ())?;
            loader(reader)
        }
    }

    fn invoke_offer(
        &self,
        arm_by: Instant,
        proof_by: Instant,
        loader: Option<impl FnOnce(LoaderOffer) -> Result<VerifiedLoaderArm, ()>>,
    ) -> Reply<()> {
        // In addition to explicit refusal, an unwinding callback revokes the
        // exact lease while any moved read end may still be retained by it.
        let mut abort = FailedHandoff(Some(self));
        let attempt = || {
            let loader = loader.ok_or(UNAVAILABLE)?;
            if !self.can_handoff() || self.accepted.load(Ordering::SeqCst) {
                return Err(UNAVAILABLE);
            }
            let deadline = bootstrap::StageDeadline::start(arm_by, self.loss.clone())?;
            let read = {
                let loss = self.loss.upgrade().ok_or(UNAVAILABLE)?;
                loss.take_native_read_end(&self.source, &self.fence)?
            };
            let reader = read.into_exact_fd(&self.source, &self.fence, &self.loss)?;
            if !self.can_handoff() || Instant::now() >= arm_by {
                return Err(UNAVAILABLE);
            }
            // No LeaseLoss or Registry lock crosses the trusted loader call.
            let taken = Arc::new(AtomicBool::new(false));
            let offer = LoaderOffer {
                reader,
                challenge: self.challenge.clone(),
                loss: self.loss.clone(),
                arm_by,
                proof_by,
                taken: Arc::clone(&taken),
            };
            let VerifiedLoaderArm(observed) = loader(offer).map_err(|()| UNAVAILABLE)?;
            if !taken.load(Ordering::SeqCst)
                || !Arc::ptr_eq(&self.challenge.nonce, &observed.nonce)
                || !self.challenge.fence.ptr_eq(&observed.fence) || !self.can_handoff()
                || !deadline.accept()
            {
                return Err(UNAVAILABLE);
            }
            self.accepted.store(true, Ordering::SeqCst);
            if !self.eligible() {
                return Err(UNAVAILABLE);
            }
            Ok(())
        };
        let result = attempt();
        if result.is_ok() {
            abort.0 = None;
        }
        result
    }
}

impl Drop for LoaderGate {
    fn drop(&mut self) {
        self.revoke();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{ErrorKind, Read};
    use std::os::unix::net::UnixStream;

    fn test_deadline() -> Instant {
        Instant::now() + Duration::from_secs(5)
    }

    fn fixture() -> (Arc<Registry>, Arc<LeaseLoss>, LoaderGate) {
        let registry = Arc::new(Registry::default());
        let (loss, gate) = stage(&registry);
        (registry, loss, gate)
    }

    fn stage(registry: &Arc<Registry>) -> (Arc<LeaseLoss>, LoaderGate) {
        let permit = Arc::new(PermitId::default());
        let epoch = {
            let mut core = registry.0.lock().unwrap();
            assert!(core.pending.is_none() && core.active.is_none());
            core.pending = Some(Arc::clone(&permit));
            Arc::clone(&core.epoch)
        };
        let loss = Arc::new(LeaseLoss(Mutex::new(LossState::default())));
        registry.arm_exact_source_loss(&epoch, &permit, |exact| loss.arm(exact)).unwrap();
        let source = Arc::new(ExactNativeSource {
            registrar: Arc::new(RegistrarIdentity), owner_loop: Arc::new(LoopIdentity),
            channel: Arc::new(ChannelIdentity), binding: Arc::new(BindingIdentity),
            load_receipt: Arc::new(LoadReceiptIdentity), generation: NonZeroU64::new(1).unwrap(),
        });
        let gate = LoaderGate::new(source, Arc::clone(&permit.fence), Arc::downgrade(&loss));
        (loss, gate)
    }

    fn read(reader: &mut UnixStream) -> Result<usize, ErrorKind> {
        reader.set_nonblocking(true).unwrap();
        reader.read(&mut [0]).map_err(|error| error.kind())
    }

    #[cfg(all(target_os = "linux", target_arch = "x86_64"))]
    #[test]
    fn clock_projection_requires_original_armed_source_and_does_not_take_reader() {
        let (reader, mut witness) = UnixStream::pair().unwrap();
        let taken = Arc::new(AtomicBool::new(false));
        let arm_by = test_deadline();
        let offer = LoaderOffer {
            reader: reader.into(),
            challenge: LoaderChallenge { nonce: Arc::new(LoaderNonce), fence: Weak::new() },
            loss: Weak::new(),
            arm_by,
            proof_by: arm_by + Duration::from_secs(1),
            taken: Arc::clone(&taken),
        };
        assert!(matches!(offer.capture_frozen_hook_clock(arm_by), Err(UNAVAILABLE)));
        assert!(!taken.load(Ordering::SeqCst));
        assert_eq!(read(&mut witness), Err(ErrorKind::WouldBlock));
        drop(offer);
        assert_eq!(read(&mut witness), Ok(0));
    }

    #[cfg(all(target_os = "linux", target_arch = "x86_64"))]
    #[test]
    fn outbound_transport_moves_one_exact_loss_reader_without_arm_evidence() {
        use super::offer_transport::{receive_fixture, PrivateOfferSender};
        use std::os::fd::AsFd;
        use std::os::unix::net::UnixDatagram;

        let (registry, _loss, gate) = fixture();
        let (sender, peer) = PrivateOfferSender::pair().unwrap();
        let peer = UnixDatagram::from(peer);
        assert!(peer.local_addr().unwrap().is_unnamed());
        assert!(peer.peer_addr().unwrap().is_unnamed());
        let mut received = None;
        let arm_by = test_deadline();
        let result = gate.handoff_to_host(
            arm_by,
            arm_by + Duration::from_secs(15),
            Some(|offer| {
                let dispatched = sender.dispatch(offer).unwrap();
                let mut reader = UnixStream::from(receive_fixture(&peer));
                let (foreign_reader, _foreign_writer) = UnixStream::pair().unwrap();
                assert!(dispatched.matches_received_fixture(reader.as_fd()));
                assert!(!dispatched.matches_received_fixture(foreign_reader.as_fd()));
                assert!(!dispatched.matches_received_fixture(peer.as_fd()));
                assert_eq!(read(&mut reader), Err(ErrorKind::WouldBlock));
                assert!(!gate.eligible());
                peer.set_nonblocking(true).unwrap();
                assert_eq!(peer.recv(&mut [0]).unwrap_err().kind(), ErrorKind::WouldBlock);
                gate.revoke();
                assert!(!dispatched.matches_received_fixture(reader.as_fd()));
                received = Some(reader);
                // A successful send and receipt of a descriptor are not arm.
                Err(())
            }),
        );
        assert!(result.is_err() && !gate.eligible());
        assert_eq!(read(&mut received.unwrap()), Ok(0));
        assert!(registry.0.lock().unwrap().pending.is_none());
    }

    #[cfg(all(target_os = "linux", target_arch = "x86_64"))]
    #[test]
    fn same_channel_child_receipt_fixture() {
        use super::offer_transport::receive_fixture;
        use std::os::fd::FromRawFd;
        use std::os::unix::net::UnixDatagram;
        if std::env::var_os("DATAFORGE_TEST_SAME_CHANNEL_RECEIPT").is_none() {
            return;
        }
        // SAFETY: this fixture gets one owned anonymous control socket as stdin.
        // Never use the stdio wrapper for that descriptor.
        let peer = unsafe { UnixDatagram::from_raw_fd(0) };
        assert!(peer.local_addr().unwrap().is_unnamed());
        assert!(peer.peer_addr().unwrap().is_unnamed());
        let mut ready = libc::pollfd {
            fd: 0,
            events: libc::POLLIN,
            revents: 0,
        };
        // SAFETY: pending poll is on the exact fixture-only stdin FD.
        assert_eq!(unsafe { libc::poll(&mut ready, 1, 15_000) }, 1);
        let reader = receive_fixture(&peer);
        let mut reader = UnixStream::from(reader);
        assert_eq!(read(&mut reader), Err(ErrorKind::WouldBlock));
        peer.set_read_timeout(Some(Duration::from_secs(15))).unwrap();
        let mut scope = [0; 21];
        assert_eq!(peer.recv(&mut scope).unwrap(), scope.len());
        assert_eq!(&scope[..5], b"DF-C1");
        scope[..5].copy_from_slice(b"DF-R1");
        assert_eq!(peer.send(&scope).unwrap(), scope.len());
        let _ = peer.recv(&mut [0]);
    }

    #[cfg(all(target_os = "linux", target_arch = "x86_64"))]
    fn spawn_same_channel_receiver(peer: OwnedFd) -> crate::ManagedChild {
        use std::os::unix::process::CommandExt;
        use std::process::{Command, Stdio};
        let (_, test_module) = module_path!().split_once("::").unwrap();
        let fixture = format!("{test_module}::same_channel_child_receipt_fixture");
        let mut cmd = Command::new(std::env::current_exe().unwrap());
        cmd.args(["--exact", fixture.as_str()]).env_clear()
            .env("DATAFORGE_TEST_SAME_CHANNEL_RECEIPT", "1")
            .process_group(0).stdin(Stdio::from(peer))
            .stdout(Stdio::null()).stderr(Stdio::null());
        let child = cmd.spawn().unwrap();
        drop(cmd);
        crate::ManagedChild::new(child).unwrap()
    }

    #[cfg(all(target_os = "linux", target_arch = "x86_64"))]
    #[test]
    fn child_receipt_reuses_dispatched_socket_scope_and_original_cutoffs_without_arming() {
        use super::offer_transport::PreparedChildLaunch;
        let (_registry, _loss, gate) = fixture();
        let arm_by = Instant::now() + Duration::from_secs(15);
        let proof_by = arm_by + Duration::from_secs(15);
        let result = gate.handoff_to_host(arm_by, proof_by, Some(|offer| {
            let ready = PreparedChildLaunch::from_fixture_offer(offer).unwrap();
            let receipt = ready.launch_fixture_with(|peer| Ok(spawn_same_channel_receiver(peer)))
                .unwrap().observe().unwrap();
            assert!(receipt.exact(&gate.challenge(), arm_by, proof_by));
            assert!(receipt.sample_installed_child(None).is_err());
            assert!(!gate.eligible());
            // Receiver observed real transport; no installed provider or
            // Python Owner is in the fixture.
            Err(())
        }));
        assert!(result.is_err() && !gate.eligible());
    }

    #[cfg(all(target_os = "linux", target_arch = "x86_64"))]
    #[test]
    fn retired_prepared_transport_does_not_release_its_child_endpoint() {
        use super::offer_transport::PreparedChildLaunch;
        let (_registry, loss, gate) = fixture();
        let mut launched = false;
        let arm_by = Instant::now() + Duration::from_secs(15);
        let result = gate.handoff_to_host(arm_by, arm_by + Duration::from_secs(15), Some(|offer| {
            let ready = PreparedChildLaunch::from_fixture_offer(offer).unwrap();
            loss.invalidate();
            let attempt = ready.launch_fixture_with(|_| {
                launched = true;
                Err(UNAVAILABLE)
            });
            assert!(attempt.is_err());
            Err(())
        }));
        assert!(result.is_err() && !gate.eligible() && !launched);
    }

    #[cfg(all(target_os = "linux", target_arch = "x86_64"))]
    #[test]
    fn lost_offer_is_refused_without_sending_a_descriptor() {
        use super::offer_transport::PrivateOfferSender;
        use std::os::unix::net::UnixDatagram;

        let (_registry, loss, gate) = fixture();
        let (sender, peer) = PrivateOfferSender::pair().unwrap();
        let peer = UnixDatagram::from(peer);
        peer.set_nonblocking(true).unwrap();
        let arm_by = test_deadline();
        let result = gate.handoff_to_host(
            arm_by,
            arm_by + Duration::from_secs(15),
            Some(|offer| {
                loss.invalidate();
                assert!(sender.dispatch(offer).is_err());
                Err(())
            }),
        );
        assert!(result.is_err() && !gate.eligible());
        assert!(peer.recv(&mut [0]).is_err());
    }

    #[test]
    fn host_offer_binds_the_exact_reader_and_existing_stage_cutoffs() {
        let (registry, _loss, gate) = fixture();
        let arm_by = test_deadline();
        let proof_by = arm_by + Duration::from_secs(15);
        let mut held = None;
        let proof = gate.handoff_to_host(arm_by, proof_by, Some(|offer: LoaderOffer| {
            let (fd, challenge, original_arm, original_proof) = offer.into_parts().unwrap();
            assert_eq!((original_arm, original_proof), (arm_by, proof_by));
            let mut reader = UnixStream::from(fd);
            assert_eq!(read(&mut reader), Err(ErrorKind::WouldBlock));
            held = Some(reader);
            // Fixture-only witness; descriptor consumption is not a real arm.
            Ok(VerifiedLoaderArm(challenge))
        })).unwrap();
        assert_eq!(proof.cutoff(), proof_by);
        assert!(proof.accept() && gate.eligible());
        drop(gate);
        assert_eq!(read(&mut held.unwrap()), Ok(0));
        assert!(registry.0.lock().unwrap().pending.is_none());
    }

    #[test]
    fn unused_offer_or_loss_before_consumption_cannot_arm() {
        let (unused_registry, _unused_loss, unused) = fixture();
        let arm_by = test_deadline();
        let proof_by = arm_by + Duration::from_secs(15);
        let unused_result = unused.handoff_to_host(arm_by, proof_by, Some(|_: LoaderOffer| {
            Ok(VerifiedLoaderArm(unused.challenge()))
        }));
        assert!(unused_result.is_err() && !unused.eligible());
        assert!(unused_registry.0.lock().unwrap().pending.is_none());

        let (registry, loss, gate) = fixture();
        let result = gate.handoff_to_host(arm_by, proof_by, Some(|offer: LoaderOffer| {
            loss.invalidate();
            assert!(offer.into_parts().is_err());
            Ok(VerifiedLoaderArm(gate.challenge()))
        }));
        assert!(result.is_err() && !gate.eligible());
        assert!(registry.0.lock().unwrap().pending.is_none());
    }

    #[test]
    fn only_typed_exact_arm_is_eligible_and_drop_closes_retained_reader() {
        let (registry, _loss, gate) = fixture();
        let challenge = gate.challenge();
        let mut held = None;
        assert!(!gate.eligible());
        gate.invoke(test_deadline(), Some(|reader| {
            held = Some(UnixStream::from(reader));
            Ok(VerifiedLoaderArm(challenge))
        })).unwrap();
        assert!(gate.eligible());
        let mut held = held.unwrap();
        assert_eq!(read(&mut held), Err(ErrorKind::WouldBlock));
        drop(gate);
        assert_eq!(read(&mut held), Ok(0));
        assert!(registry.0.lock().unwrap().pending.is_none());
    }

    #[test]
    fn loader_missing_and_foreign_witness_retire_only_submitted_scope() {
        let (missing_registry, _missing_loss, missing) = fixture();
        assert!(missing.invoke(test_deadline(), None::<fn(OwnedFd) -> Result<VerifiedLoaderArm, ()>>).is_err());
        assert!(!missing.eligible());
        assert!(missing_registry.0.lock().unwrap().pending.is_none());

        let (registry, _loss, gate) = fixture();
        let (other_registry, _other_loss, other) = fixture();
        let mut held = None;
        assert!(gate.invoke(test_deadline(), Some(|reader| {
            held = Some(UnixStream::from(reader));
            Ok(VerifiedLoaderArm(other.challenge()))
        })).is_err());
        assert_eq!(read(&mut held.unwrap()), Ok(0));
        assert!(!gate.eligible());
        assert!(registry.0.lock().unwrap().pending.is_none());
        assert!(other.fence.live() && other_registry.0.lock().unwrap().pending.is_some());
    }

    #[test]
    fn callback_refusal_and_loss_during_exact_typed_return_never_arm() {
        let (registry, _loss, gate) = fixture();
        let mut held = None;
        assert!(gate.invoke(test_deadline(), Some(|reader| {
            held = Some(UnixStream::from(reader));
            Err(())
        })).is_err());
        assert_eq!(read(&mut held.unwrap()), Ok(0));
        assert!(registry.0.lock().unwrap().pending.is_none());

        let (_registry, loss, gate) = fixture();
        let challenge = gate.challenge();
        let mut held = None;
        assert!(gate.invoke(test_deadline(), Some(|reader| {
            held = Some(UnixStream::from(reader));
            loss.invalidate();
            Ok(VerifiedLoaderArm(challenge))
        })).is_err());
        assert_eq!(read(&mut held.unwrap()), Ok(0));
        assert!(!gate.eligible());
    }

    #[test]
    fn document_rotation_during_handoff_denies_late_arm_and_preserves_successor() {
        let (registry, original, gate) = fixture();
        let epoch = Arc::clone(&registry.0.lock().unwrap().epoch);
        let deadline = Instant::now() + Duration::from_secs(60);
        let mut successor = None;
        let result = gate.handoff(
            deadline,
            deadline + Duration::from_secs(5),
            Some(|reader| {
                let mut reader = UnixStream::from(reader);
                assert_eq!(read(&mut reader), Err(ErrorKind::WouldBlock));

                // Simulate the Registry callback, not a Wry navigation. The
                // writer must close before the still-live loader returns.
                registry.invalidate_document();
                assert!(!epoch.live() && !gate.fence.live());
                assert_eq!(read(&mut reader), Ok(0));

                // Replace the lease in the SAME registry before the old
                // callback's otherwise exact response can reach the gate.
                let (next_loss, next) = stage(&registry);
                let mut next_reader = None;
                next.invoke(
                    deadline,
                    Some(|fd| {
                        next_reader = Some(UnixStream::from(fd));
                        Ok(VerifiedLoaderArm(next.challenge()))
                    }),
                )
                .unwrap();
                successor = Some((next_loss, next, next_reader.unwrap()));
                Ok(VerifiedLoaderArm(gate.challenge()))
            }),
        );
        assert!(result.is_err() && !gate.eligible());
        let (next_loss, next, mut reader) = successor.expect("replacement was armed");
        drop(gate);
        original.invalidate();
        assert!(next.eligible());
        assert_eq!(read(&mut reader), Err(ErrorKind::WouldBlock));
        {
            let core = registry.0.lock().unwrap();
            assert!(!Arc::ptr_eq(&epoch, &core.epoch) && core.epoch.live());
            assert!(Arc::ptr_eq(&core.pending.as_ref().unwrap().fence, &next.fence));
        }
        registry.invalidate_document();
        assert!(next_loss.0.lock().unwrap().lost && !next.eligible());
        assert_eq!(read(&mut reader), Ok(0));
        assert!(registry.0.lock().unwrap().pending.is_none());
        assert!(Instant::now() < deadline);
    }

    #[test]
    fn unwinding_loader_closes_moved_reader_before_return_to_caller() {
        let (registry, _loss, gate) = fixture();
        let mut held = None;
        let unwind = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            let _ = gate.invoke(test_deadline(), Some(|reader| {
                held = Some(UnixStream::from(reader));
                panic!("synthetic loader unwind");
            }));
        }));
        assert!(unwind.is_err());
        assert!(!gate.eligible());
        assert_eq!(read(&mut held.unwrap()), Ok(0));
        assert!(registry.0.lock().unwrap().pending.is_none());
    }

    #[test]
    fn reader_retirement_purges_without_registry_and_is_not_eof_or_slot_retire() {
        let (registry, loss, gate) = fixture();
        let challenge = gate.challenge();
        let retire_reader = challenge.clone();
        let mut held = None;
        gate.invoke(test_deadline(), Some(|reader| {
            held = Some(UnixStream::from(reader));
            Ok(VerifiedLoaderArm(challenge))
        })).unwrap();
        let mut held = held.unwrap();
        let epoch = Arc::clone(&registry.0.lock().unwrap().epoch);
        let (port, mailbox) = bridge::pair_fenced(epoch, Arc::clone(&gate.fence));
        gate.fence.track(&port).unwrap();
        assert!(port.read_committed().unwrap().is_none());
        let ticket = mailbox.take_demand().expect("fixture demand");

        let registry_lock = registry.0.lock().unwrap();
        let (signal, seen) = std::sync::mpsc::channel();
        let retire = std::thread::spawn(move || {
            retire_reader.seal_retired();
            let _ = signal.send(());
        });
        let returned = seen.recv_timeout(Duration::from_secs(3));
        let denied = !gate.eligible();
        let purged = port.closed_and_empty();
        let stale = mailbox.complete(&ticket, &Ok(None));
        let still_open = read(&mut held);
        let still_pending = registry_lock.pending.is_some();
        drop(registry_lock);
        retire.join().unwrap();
        assert!(returned.is_ok() && denied && purged && still_pending);
        assert_eq!(stale, Offer::Stale);
        assert_eq!(still_open, Err(ErrorKind::WouldBlock));
        loss.invalidate();
        assert_eq!(read(&mut held), Ok(0));
        assert!(registry.0.lock().unwrap().pending.is_none());
    }

    #[test]
    fn later_exact_source_loss_rechecks_eligibility_before_next_stage() {
        let (_registry, loss, gate) = fixture();
        let challenge = gate.challenge();
        let mut held = None;
        gate.invoke(test_deadline(), Some(|reader| {
            held = Some(UnixStream::from(reader));
            Ok(VerifiedLoaderArm(challenge))
        })).unwrap();
        assert!(gate.eligible());
        loss.invalidate();
        assert!(!gate.eligible());
        assert_eq!(read(&mut held.unwrap()), Ok(0));
    }

    #[test]
    fn expired_before_offer_never_moves_a_reader_or_retires_another_lane() {
        let (registry, _loss, gate) = fixture();
        let (_other_registry, _other_loss, other) = fixture();
        let mut called = false;
        let result = gate.invoke(Instant::now(), Some(|_| {
            called = true;
            Ok(VerifiedLoaderArm(gate.challenge()))
        }));
        assert!(result.is_err() && !called && !gate.eligible());
        assert!(!gate.fence.live() && registry.0.lock().unwrap().pending.is_none());
        assert!(other.fence.live());
    }

    #[test]
    fn deadline_closes_writer_during_stalled_callback_and_denies_late_arm() {
        let (registry, loss, gate) = fixture();
        let challenge = gate.challenge();
        let (wake, observed) = std::sync::mpsc::channel();
        loss.0.lock().unwrap().wake = Some(Box::new(move || { let _ = wake.send(()); }));
        let mut eof_before_return = false;
        let cutoff = Instant::now() + Duration::from_millis(400);
        let result = gate.invoke(cutoff, Some(|reader| {
            let mut reader = UnixStream::from(reader);
            reader.set_read_timeout(Some(Duration::from_secs(3))).unwrap();
            // An authenticated but stalled adapter holds the read half. Even
            // if presentation cleanup is busy, it must see EOF before return.
            let held = registry.0.lock().unwrap();
            let eof = reader.read(&mut [0]);
            let woke = observed.recv_timeout(Duration::from_secs(2));
            eof_before_return = matches!(eof, Ok(0)) && woke.is_ok()
                && !gate.fence.live() && held.pending.is_some();
            drop(held);
            Ok(VerifiedLoaderArm(challenge))
        }));
        assert!(eof_before_return && Instant::now() >= cutoff);
        assert!(result.is_err() && !gate.eligible());
    }

    #[test]
    fn timely_arm_does_not_keep_a_timer_for_the_next_stage() {
        let (_registry, loss, gate) = fixture();
        let before = Arc::weak_count(&loss);
        let challenge = gate.challenge();
        let mut held = None;
        gate.invoke(Instant::now() + Duration::from_secs(60), Some(|reader| {
            held = Some(UnixStream::from(reader));
            Ok(VerifiedLoaderArm(challenge))
        })).unwrap();
        // The watchdog's weak reference must go away without waiting for
        // the arm cutoff. No real cold load or Ready timeout is involved.
        let wait = Instant::now() + Duration::from_secs(2);
        while Arc::weak_count(&loss) > before && Instant::now() < wait {
            std::thread::sleep(Duration::from_millis(1));
        }
        assert_eq!(Arc::weak_count(&loss), before);
        assert!(gate.eligible());
        assert_eq!(read(&mut held.unwrap()), Err(ErrorKind::WouldBlock));
    }

    #[test]
    fn owner_proof_timeout_after_arm_closes_only_its_reader_without_polling() {
        let (registry, loss, gate) = fixture();
        let (_other_registry, _other_loss, other) = fixture();
        let challenge = gate.challenge();
        let (wake, observed) = std::sync::mpsc::channel();
        loss.0.lock().unwrap().wake = Some(Box::new(move || { let _ = wake.send(()); }));
        let mut held = None;
        let proof_by = Instant::now() + Duration::from_secs(1);
        let arm_by = proof_by - Duration::from_millis(100);
        let proof = gate.handoff(arm_by, proof_by, Some(|reader| {
            held = Some(UnixStream::from(reader));
            Ok(VerifiedLoaderArm(challenge))
        })).unwrap();
        assert!(gate.eligible());
        let mut reader = held.unwrap();
        reader.set_read_timeout(Some(Duration::from_secs(3))).unwrap();

        // No attach attempt and no runtime poll. Registry cleanup is blocked.
        let locked = registry.0.lock().unwrap();
        let eof = reader.read(&mut [0]);
        let woke = observed.recv_timeout(Duration::from_secs(2));
        let pending = locked.pending.is_some();
        drop(locked);
        assert!(matches!(eof, Ok(0)) && woke.is_ok() && pending);
        assert!(Instant::now() >= proof_by && !proof.accept());
        assert!(!gate.eligible() && other.fence.live());
    }

    #[test]
    fn owner_proof_budget_must_follow_arm_and_cannot_refresh_the_cutoff() {
        let (_registry, _loss, gate) = fixture();
        let arm_by = test_deadline();
        let mut called = false;
        let result = gate.handoff(arm_by, arm_by, Some(|_| {
            called = true;
            Ok(VerifiedLoaderArm(gate.challenge()))
        }));
        assert!(result.is_err() && !called && !gate.eligible());

        let (_registry, _loss, gate) = fixture();
        let mut held = None;
        let proof_by = arm_by + Duration::from_secs(30);
        let proof = gate.handoff(arm_by, proof_by, Some(|reader| {
            held = Some(UnixStream::from(reader));
            Ok(VerifiedLoaderArm(gate.challenge()))
        })).unwrap();
        assert_eq!(proof.cutoff(), proof_by);
        assert!(proof.accept() && gate.eligible());
        assert_eq!(read(&mut held.unwrap()), Err(ErrorKind::WouldBlock));
    }

    #[test]
    fn late_proof_never_publishes_even_if_its_watchdog_has_not_run() {
        let late = LeaseFence::default();
        assert!(late.ready());
        assert!(!late.publish_before(Instant::now()));
        assert!(!late.published());

        let timely = LeaseFence::default();
        assert!(timely.ready());
        assert!(timely.publish_before(test_deadline()));
        assert!(!timely.publish_before(test_deadline()));
    }
}
