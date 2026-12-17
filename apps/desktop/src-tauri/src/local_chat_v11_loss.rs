//! Linux-only EOF handoff for an already authenticated native lease.
//! No peer authenticator, child spawn, fd inheritance, renderer, or worker
//! cleanup evidence. A future trusted caller transfers this exact read end.

use super::*;
use std::net::Shutdown;
use std::os::fd::OwnedFd;
use std::os::unix::net::UnixStream;

/// Sole Rust writer held by LeaseLoss; no write, clone, fd getter or transfer.
pub(super) struct LossWriter {
    _end: UnixStream,
}

/// Non-serializable, one-time handoff. The identities stay native-local; the
/// descriptor stays CLOEXEC until an explicitly authorized bootstrap.
pub(super) struct LossReadEnd {
    end: UnixStream,
    source: Weak<ExactNativeSource>,
    fence: Weak<LeaseFence>,
    loss: Weak<LeaseLoss>,
}

/// Native-only signal for the bounded child receipt poll. This uses a new
/// pair, not a copy of the moved loss reader or the child's control socket.
pub(super) struct ReceiptWaitEnd {
    reader: OwnedFd,
    loss: Weak<LeaseLoss>,
}

impl ReceiptWaitEnd {
    pub(super) fn fd(&self) -> &OwnedFd { &self.reader }
}

impl Drop for ReceiptWaitEnd {
    fn drop(&mut self) {
        if let Some(loss) = self.loss.upgrade() {
            let writer = loss.0.lock().unwrap_or_else(|err| err.into_inner()).receipt_wake.take();
            drop(writer); // no extra writer after a successful observation
        }
    }
}

impl LeaseLoss {
    pub(super) fn take_receipt_wait_end(
        self: &Arc<Self>,
        expected: &Weak<LeaseFence>,
    ) -> Reply<ReceiptWaitEnd> {
        let (writer, reader) = UnixStream::pair().map_err(|_| UNAVAILABLE)?;
        writer.shutdown(Shutdown::Read).map_err(|_| UNAVAILABLE)?;
        reader.shutdown(Shutdown::Write).map_err(|_| UNAVAILABLE)?;
        let mut state = self.0.lock().map_err(|_| UNAVAILABLE)?;
        if state.lost || state.writer.is_none() || state.receipt_wait_claimed
            || !state.armed.as_ref().is_some_and(|exact| exact.fence.ptr_eq(expected))
            || !expected.upgrade().is_some_and(|fence| fence.live())
        {
            return Err(UNAVAILABLE);
        }
        state.receipt_wait_claimed = true;
        state.receipt_wake = Some(LossWriter { _end: writer });
        Ok(ReceiptWaitEnd { reader: reader.into(), loss: Arc::downgrade(self) })
    }

    pub(super) fn take_native_read_end(
        self: &Arc<Self>,
        source: &Arc<ExactNativeSource>,
        fence: &Arc<LeaseFence>,
    ) -> Reply<LossReadEnd> {
        // No names or rendezvous; both halves are directional before transfer.
        let (writer, reader) = UnixStream::pair().map_err(|_| UNAVAILABLE)?;
        writer.shutdown(Shutdown::Read).map_err(|_| UNAVAILABLE)?;
        reader.shutdown(Shutdown::Write).map_err(|_| UNAVAILABLE)?;
        let fence_id = Arc::downgrade(fence);
        let mut state = self.0.lock().map_err(|_| UNAVAILABLE)?;
        if state.lost || !fence.live() || state.writer.is_some()
            || !state.armed.as_ref().is_some_and(|exact| exact.fence.ptr_eq(&fence_id))
        {
            return Err(UNAVAILABLE);
        }
        state.writer = Some(LossWriter { _end: writer });
        Ok(LossReadEnd {
            end: reader,
            source: Arc::downgrade(source),
            fence: fence_id,
            loss: Arc::downgrade(self),
        })
    }
}

impl LossReadEnd {
    pub(super) fn into_exact_fd(
        self,
        source: &Arc<ExactNativeSource>,
        fence: &Arc<LeaseFence>,
        loss: &Weak<LeaseLoss>,
    ) -> Reply<OwnedFd> {
        if !self.source.ptr_eq(&Arc::downgrade(source))
            || !self.fence.ptr_eq(&Arc::downgrade(fence)) || !self.loss.ptr_eq(loss)
        {
            return Err(UNAVAILABLE);
        }
        // Preserve sticky EOF if loss won after pairing but before transfer.
        // Having an fd is not proof of a live, authenticated Owner.
        Ok(self.end.into())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{ErrorKind, Read};

    fn scope() -> (
        Arc<Registry>, Arc<DocumentEpoch>, Arc<PermitId>,
        Arc<LeaseLoss>, Arc<ExactNativeSource>,
    ) {
        let registry = Arc::new(Registry::default());
        let permit = Arc::new(PermitId::default());
        let epoch = {
            let mut core = registry.0.lock().unwrap();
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
        (registry, epoch, permit, loss, source)
    }

    #[test]
    fn anonymous_one_use_and_wrong_exact_lifetime_refused() {
        let (_registry, _epoch, permit, loss, source) = scope();
        let (_other_registry, _, other_permit, other_loss, other_source) = scope();
        let reader = loss.take_native_read_end(&source, &permit.fence).unwrap();
        assert!(reader.end.local_addr().unwrap().is_unnamed());
        assert!(reader.end.peer_addr().unwrap().is_unnamed());
        assert!(loss.take_native_read_end(&source, &permit.fence).is_err());
        assert!(reader.into_exact_fd(&other_source, &other_permit.fence,
            &Arc::downgrade(&other_loss)).is_err());
        assert!(loss.take_native_read_end(&source, &permit.fence).is_err());
    }

    #[test]
    fn loss_purges_mailbox_then_eof_before_contended_registry_without_poll() {
        let (registry, epoch, permit, loss, source) = scope();
        let offered = loss.take_native_read_end(&source, &permit.fence).unwrap();
        let (port, mailbox) = bridge::pair_fenced(epoch, Arc::clone(&permit.fence));
        permit.fence.track(&port).unwrap();
        assert!(port.read_committed().unwrap().is_none());
        let ticket = mailbox.take_demand().expect("fixture demand");
        let mut reader = UnixStream::from(offered.into_exact_fd(
            &source, &permit.fence, &Arc::downgrade(&loss),
        ).unwrap());
        let mut byte = [0];
        reader.set_nonblocking(true).unwrap();
        assert_eq!(reader.read(&mut byte).unwrap_err().kind(), ErrorKind::WouldBlock);
        reader.set_nonblocking(false).unwrap();
        reader.set_read_timeout(Some(Duration::from_secs(3))).unwrap();
        let registry_lock = registry.0.lock().unwrap();
        let trigger = Arc::clone(&loss);
        let retire = std::thread::spawn(move || trigger.invalidate());
        let read = reader.read(&mut byte);
        let purged = port.closed_and_empty();
        let stale = mailbox.complete(&ticket, &Ok(None));
        let pending = registry_lock.pending.is_some();
        // Unlock and join even if EOF timed out.
        drop(registry_lock);
        retire.join().unwrap();
        assert_eq!(read.unwrap(), 0);
        assert!(pending && purged);
        assert_eq!(stale, Offer::Stale);
        assert!(registry.0.lock().unwrap().pending.is_none());
    }

    #[test]
    fn loss_before_handoff_is_sticky_and_another_lane_is_silent() {
        let (_registry, _, a, loss_a, source_a) = scope();
        let (_other_registry, _, b, loss_b, source_b) = scope();
        let end_a = loss_a.take_native_read_end(&source_a, &a.fence).unwrap();
        let end_b = loss_b.take_native_read_end(&source_b, &b.fence).unwrap();
        loss_a.invalidate();
        loss_a.invalidate();
        assert!(loss_a.take_native_read_end(&source_a, &a.fence).is_err());
        let mut reader_a = UnixStream::from(end_a.into_exact_fd(
            &source_a, &a.fence, &Arc::downgrade(&loss_a),
        ).unwrap());
        let mut reader_b = UnixStream::from(end_b.into_exact_fd(
            &source_b, &b.fence, &Arc::downgrade(&loss_b),
        ).unwrap());
        reader_a.set_nonblocking(true).unwrap();
        reader_b.set_nonblocking(true).unwrap();
        let mut byte = [0];
        assert_eq!(reader_a.read(&mut byte).unwrap(), 0);
        assert_eq!(reader_b.read(&mut byte).unwrap_err().kind(), ErrorKind::WouldBlock);
        assert!(b.fence.live());
    }
}
