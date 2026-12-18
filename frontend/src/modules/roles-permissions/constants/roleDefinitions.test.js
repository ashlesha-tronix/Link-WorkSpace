import test from 'node:test';
import assert from 'node:assert/strict';
import { isProjectAccessibleToUser } from './roleDefinitions.js';

const orgId = 'org_alpha';

test('isProjectAccessibleToUser treats both restricted and legacy private visibilities as restricted', () => {
  const restrictedProj = {
    id: 'p_res',
    organization_id: orgId,
    visibility: 'restricted',
    lead_id: 'u_lead',
    members: [{ user_id: 'u_member', role: 'member' }],
  };
  const privateProj = {
    id: 'p_priv',
    organization_id: orgId,
    visibility: 'Private ',
    lead_id: 'u_lead',
    members: [{ user_id: 'u_member', role: 'member' }],
  };

  for (const proj of [restrictedProj, privateProj]) {
    // Organization owner retains governance visibility
    assert.equal(isProjectAccessibleToUser({ id: 'u_owner', role: 'owner', organization_id: orgId }, proj), true);

    // Project lead & explicitly allocated members have access
    assert.equal(isProjectAccessibleToUser({ id: 'u_lead', role: 'lead', organization_id: orgId }, proj), true);
    assert.equal(isProjectAccessibleToUser({ id: 'u_member', role: 'member', organization_id: orgId }, proj), true);

    // Non-member admin, manager, lead, member, and viewer are denied
    assert.equal(isProjectAccessibleToUser({ id: 'u_admin', role: 'admin', organization_id: orgId }, proj), false);
    assert.equal(isProjectAccessibleToUser({ id: 'u_mgr', role: 'manager', organization_id: orgId }, proj), false);
    assert.equal(isProjectAccessibleToUser({ id: 'u_other_lead', role: 'lead', organization_id: orgId }, proj), false);
    assert.equal(isProjectAccessibleToUser({ id: 'u_outsider', role: 'member', organization_id: orgId }, proj), false);
    assert.equal(isProjectAccessibleToUser({ id: 'u_viewer', role: 'viewer', organization_id: orgId }, proj), false);
  }
});

test('isProjectAccessibleToUser preserves organization-wide access for public projects and revokes on removal', () => {
  const publicProj = {
    id: 'p_pub',
    organization_id: orgId,
    visibility: 'organization',
    lead_id: 'u_lead',
    members: [],
  };
  assert.equal(isProjectAccessibleToUser({ id: 'u_outsider', role: 'member', organization_id: orgId }, publicProj), true);

  const restrictedWithMember = {
    id: 'p_res',
    organization_id: orgId,
    visibility: 'restricted',
    lead_id: 'u_lead',
    members: [{ user_id: 'u_member', role: 'member' }],
  };
  const user = { id: 'u_member', role: 'member', organization_id: orgId };
  assert.equal(isProjectAccessibleToUser(user, restrictedWithMember), true);

  const afterRemoval = { ...restrictedWithMember, members: [] };
  assert.equal(isProjectAccessibleToUser(user, afterRemoval), false);
});
