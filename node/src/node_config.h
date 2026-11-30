#pragma once

/*
 * Defaults for the door node. Override per board with build flags, e.g.
 *
 *   build_flags = -DHEMNYCKEL_LOCK_ENTITY=\"lock.kallardorren\"
 *
 * The lock entity id is the door's identity; door_id is derived from it.
 * Never invent a separate door id — see docs/proximity.md.
 */

#ifndef HEMNYCKEL_VERSION
#define HEMNYCKEL_VERSION "0.1.0-poc"
#endif

#ifndef HEMNYCKEL_LOCK_ENTITY
#define HEMNYCKEL_LOCK_ENTITY "lock.ytterdorren"
#endif
