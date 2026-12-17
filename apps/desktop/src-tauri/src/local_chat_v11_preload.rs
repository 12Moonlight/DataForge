//! Private pre-load binding for one Desktop attempt. Reservation is not an
//! installer, startup permit, measured Owner, HTTP capability or Ready.
use super::{
    registrar::LeaseLoss, valid_model, Arc, ExactNativeSource, Instant, LeaseFence,
    Reply, VerifiedOwnerProof, Weak, UNAVAILABLE,
};

struct ReservationIdentity;

/// Opaque native-local challenge; contains no worker handle, authority or
/// value suitable for IPC. Send only to an independently trusted verifier.
#[derive(Clone)]
pub(super) struct LoadObservationScope {
    attempt: Arc<ReservationIdentity>,
    original: Weak<ExactNativeSource>,
    fence: Weak<LeaseFence>,
    loss: Weak<LeaseLoss>,
    reserved_at: Instant,
    cutoff: Instant,
}

impl LoadObservationScope {
    fn same(&self, other: &Self) -> bool {
        Arc::ptr_eq(&self.attempt, &other.attempt)
            && self.original.ptr_eq(&other.original)
            && self.fence.ptr_eq(&other.fence)
            && self.loss.ptr_eq(&other.loss)
            && self.reserved_at == other.reserved_at && self.cutoff == other.cutoff
    }

    fn current_at(&self, now: Instant) -> bool {
        now >= self.reserved_at && now < self.cutoff
            && self.loss.strong_count() != 0
            && self.fence.upgrade().is_some_and(|fence| fence.live())
    }
}

#[derive(PartialEq, Eq)]
enum LoadPurpose { DesktopChat, ServeHttp }

/// No issuer exists. A future issuer must have independently verified actual
/// loaded model bytes, original Owner-loop binding, and the retained worker
/// lifetime, not a transport packet, receipt slot, caller Boolean or PID.
pub(super) struct MeasuredOwnerLoad {
    scope: LoadObservationScope,
    model_id: String,
    purpose: LoadPurpose,
    measured_at: Instant,
}

/// Only successful native materialization produces this exact, timed witness.
pub(super) struct BoundLoadReceipt(LoadObservationScope);
impl BoundLoadReceipt {
    pub(super) fn still_exact(&self, source: &Arc<ExactNativeSource>, fence: &Arc<LeaseFence>) -> bool {
        self.0.original.ptr_eq(&Arc::downgrade(source))
            && self.0.fence.ptr_eq(&Arc::downgrade(fence))
            && self.0.current_at(Instant::now())
    }
}

/// Linear: one reservation, one attempted consumption. This type purposefully
/// has no worker start, IPC, proof emission, or HTTP authority API.
pub(super) struct DesktopLoadReservation {
    original: Arc<ExactNativeSource>,
    fence: Arc<LeaseFence>,
    expected_model: String,
    scope: LoadObservationScope,
}

impl DesktopLoadReservation {
    pub(super) fn reserve(
        original: Arc<ExactNativeSource>, fence: Arc<LeaseFence>, loss: Weak<LeaseLoss>,
        expected_model: String, cutoff: Instant,
    ) -> Reply<Self> {
        let now = Instant::now();
        let scope = LoadObservationScope {
            attempt: Arc::new(ReservationIdentity),
            original: Arc::downgrade(&original), fence: Arc::downgrade(&fence),
            loss, reserved_at: now, cutoff,
        };
        if !valid_model(&expected_model) || !scope.current_at(now) {
            return Err(UNAVAILABLE);
        }
        Ok(Self { original, fence, expected_model, scope })
    }

    pub(super) fn scope(&self) -> &LoadObservationScope { &self.scope }

    fn matches_measurement(
        &self, scope: &LoadObservationScope, model_id: &str, purpose: &LoadPurpose,
        measured_at: Instant, now: Instant,
    ) -> bool {
        self.scope.same(scope) && self.scope.current_at(now)
            && measured_at >= self.scope.reserved_at && measured_at <= now
            && measured_at < self.scope.cutoff
            && purpose == &LoadPurpose::DesktopChat && model_id == self.expected_model.as_str()
    }

    pub(super) fn materialize(self, measured: Option<MeasuredOwnerLoad>) -> Reply<VerifiedOwnerProof> {
        let measured = measured.ok_or(UNAVAILABLE)?;
        if !self.matches_measurement(
            &measured.scope, &measured.model_id, &measured.purpose, measured.measured_at, Instant::now(),
        ) || !self.scope.current_at(Instant::now()) {
            return Err(UNAVAILABLE);
        }
        Ok(VerifiedOwnerProof {
            original: self.original, fence: self.fence, model_id: measured.model_id,
            measured: BoundLoadReceipt(self.scope),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::local_chat_v11::{
        registrar::fixture_lifecycle_signal, BindingIdentity, ChannelIdentity, LoadReceiptIdentity,
        LoopIdentity, NonZeroU64, RegistrarIdentity,
    };
    use std::time::Duration;

    fn input() -> (Arc<ExactNativeSource>, Arc<LeaseFence>, Arc<LeaseLoss>, String) {
        let original = Arc::new(ExactNativeSource {
            registrar: Arc::new(RegistrarIdentity), owner_loop: Arc::new(LoopIdentity),
            channel: Arc::new(ChannelIdentity), binding: Arc::new(BindingIdentity),
            load_receipt: Arc::new(LoadReceiptIdentity), generation: NonZeroU64::new(1).unwrap(),
        });
        let fence = Arc::new(LeaseFence::default());
        (original, fence, fixture_lifecycle_signal(), format!("df-{}", "a".repeat(64)))
    }

    #[test]
    fn reservation_does_not_make_a_measured_owner_and_requires_a_live_scope() {
        let (source, fence, loss, model) = input();
        let cutoff = Instant::now() + Duration::from_secs(15);
        let reserved = DesktopLoadReservation::reserve(
            Arc::clone(&source), Arc::clone(&fence), Arc::downgrade(&loss), model.clone(), cutoff,
        ).unwrap();
        assert!(reserved.materialize(None).is_err());
        fence.close();
        assert!(DesktopLoadReservation::reserve(
            source, fence, Arc::downgrade(&loss), model, cutoff,
        ).is_err());
    }

    #[test]
    fn desktop_measurement_shape_rejects_foreign_attempt_model_or_serve_purpose() {
        let (source, fence, loss, model) = input();
        let cutoff = Instant::now() + Duration::from_secs(15);
        let reserve = || DesktopLoadReservation::reserve(
            Arc::clone(&source), Arc::clone(&fence), Arc::downgrade(&loss), model.clone(), cutoff,
        ).unwrap();
        let (one, two) = (reserve(), reserve());
        let now = Instant::now();
        let purpose = LoadPurpose::DesktopChat;
        // Exercise only the matcher, never manufacture MeasuredOwnerLoad.
        assert!(one.matches_measurement(one.scope(), &model, &purpose, now, now));
        assert!(!one.matches_measurement(two.scope(), &model, &purpose, now, now));
        let (other_source, other_fence, other_loss, _) = input();
        let mut wrong_source = one.scope().clone();
        wrong_source.original = Arc::downgrade(&other_source);
        let mut wrong_fence = one.scope().clone();
        wrong_fence.fence = Arc::downgrade(&other_fence);
        let mut wrong_loss = one.scope().clone();
        wrong_loss.loss = Arc::downgrade(&other_loss);
        for foreign in [wrong_source, wrong_fence, wrong_loss] {
            assert!(!one.matches_measurement(&foreign, &model, &purpose, now, now));
        }
        let other_model = format!("df-{}", "b".repeat(64));
        assert!(!one.matches_measurement(one.scope(), &other_model, &purpose, now, now));
        assert!(!one.matches_measurement(one.scope(), &model, &LoadPurpose::ServeHttp, now, now));
    }

    #[test]
    fn original_cutoff_and_source_lifetime_do_not_renew_at_measurement() {
        let (source, fence, loss, model) = input();
        let cutoff = Instant::now() + Duration::from_secs(15);
        let reserved = DesktopLoadReservation::reserve(
            source, Arc::clone(&fence), Arc::downgrade(&loss), model.clone(), cutoff,
        ).unwrap();
        let scope = reserved.scope();
        let observed = scope.reserved_at;
        let purpose = LoadPurpose::DesktopChat;
        assert!(!reserved.matches_measurement(scope, &model, &purpose, observed, cutoff));
        let too_early = observed.checked_sub(Duration::from_nanos(1)).unwrap();
        assert!(!reserved.matches_measurement(scope, &model, &purpose, too_early, observed));
        let unobserved = observed + Duration::from_nanos(1);
        assert!(!reserved.matches_measurement(scope, &model, &purpose, unobserved, observed));
        drop(loss);
        assert!(!reserved.matches_measurement(scope, &model, &purpose, observed, observed));
    }
}
