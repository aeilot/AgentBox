//! A private VM uses either a single exclusive stream or up to eight
//! independently revocable member streams. The high-water mark is retained
//! even when a lane is idle, fencing a delayed descriptor from its old owner.
use super::Session;
use agentbox::protocol::{self as wire, Input};
use serde::{Deserialize, Serialize};
use std::{future::poll_fn, pin::pin, task::Poll};

pub const LANES: usize = 8;

#[derive(Serialize, Deserialize, Clone, Copy, Debug)]
pub struct Member {
    pub lane: usize,
    pub serial: i64,
}

#[derive(Default)]
pub(super) struct Streams {
    pub shared: bool,
    pub active: [Option<Session>; LANES],
    pub closed: [i64; LANES],
    next: usize,
}

impl Streams {
    pub fn running(&self) -> bool {
        self.active.iter().any(Option::is_some)
    }

    pub fn lane(&self, member: Option<Member>) -> Option<usize> {
        match (self.shared, member) {
            (false, None) => Some(0),
            (true, Some(m)) if m.lane < LANES && m.serial > self.closed[m.lane] => Some(m.lane),
            _ => None,
        }
    }

    pub fn locate(&self, execution: &str) -> Option<usize> {
        self.active
            .iter()
            .position(|s| s.as_ref().is_some_and(|s| s.execution == execution))
    }

    // All partial input stays in the per-stream decoder across select! turns.
    // Start after the last successful read so a single writer cannot monopolize stdin.
    pub async fn read(&mut self) -> (usize, wire::Result<Input>) {
        poll_fn(|cx| {
            for d in 0..LANES {
                let lane = (self.next + d) % LANES;
                let Some(session) = self.active[lane].as_mut() else {
                    continue;
                };
                if let Poll::Ready(frame) = pin!(session.input()).poll(cx) {
                    self.next = (lane + 1) % LANES;
                    return Poll::Ready((lane, frame));
                }
            }
            Poll::Pending
        })
        .await
    }
}

#[test]
fn fence_survives_an_idle_lane_and_does_not_revoke_the_next_member() {
    let mut streams = Streams::default();
    let old = Some(Member { lane: 2, serial: 6 });
    assert_eq!(streams.lane(None), Some(0));
    assert_eq!(streams.lane(old), None);
    streams.shared = true;
    assert_eq!(streams.lane(None), None);
    assert_eq!(streams.lane(old), Some(2));
    streams.closed[2] = 6;
    assert_eq!(streams.lane(old), None);
    assert_eq!(streams.lane(Some(Member { lane: 2, serial: 7 })), Some(2));
    assert_eq!(streams.lane(Some(Member { lane: 1, serial: 3 })), Some(1));
}
