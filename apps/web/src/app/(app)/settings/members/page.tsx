"use client";

/**
 * Members and invitations.
 *
 * Role-gated controls are hidden for a MEMBER, but hiding is presentation, not
 * enforcement: every one of these routes is `require_role(ADMIN)` server-side
 * (API §1.4), and a MEMBER who calls them directly gets a 403. The UI mirrors
 * the server's rules so nobody is shown a button that will fail.
 */

import * as React from "react";

import { Button } from "@/components/ui/button";
import { Card, CardDescription, CardTitle } from "@/components/ui/card";
import { Input, Label, Select } from "@/components/ui/input";
import {
  errorMessage,
  useChangeRole,
  useInvitations,
  useInviteMember,
  useMe,
  useMembers,
  useRemoveMember,
  useRevokeInvitation,
} from "@/lib/api";

export default function MembersPage() {
  const { data: me } = useMe();
  const { data: members } = useMembers();
  const { data: invitations } = useInvitations();

  const inviteMember = useInviteMember();
  const revokeInvitation = useRevokeInvitation();
  const removeMember = useRemoveMember();
  const changeRole = useChangeRole();

  const [email, setEmail] = React.useState("");
  const [role, setRole] = React.useState<"ADMIN" | "MEMBER">("MEMBER");

  const isAdmin = me?.role === "OWNER" || me?.role === "ADMIN";

  async function onInvite(event: React.FormEvent) {
    event.preventDefault();
    await inviteMember.mutateAsync({ email: email.trim(), role });
    setEmail("");
  }

  return (
    <div className="grid gap-8">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight">Members</h1>
        <p className="mt-2 text-sm text-muted-foreground">
          Everyone here can see your receivables and approve outbound messages.
        </p>
      </div>

      <Card>
        <CardTitle>Team</CardTitle>
        <ul className="mt-4 divide-y divide-border">
          {members?.data.map((membership) => {
            const isSelf = membership.user.id === me?.user.id;
            const isOwner = membership.role === "OWNER";
            return (
              <li
                key={membership.id}
                className="flex items-center justify-between gap-4 py-3"
              >
                <div>
                  <p className="text-sm font-medium">
                    {membership.user.name || membership.user.email}
                    {isSelf && (
                      <span className="ml-2 text-xs text-muted-foreground">you</span>
                    )}
                  </p>
                  <p className="text-sm text-muted-foreground">{membership.user.email}</p>
                </div>

                <div className="flex items-center gap-2">
                  {/* The owner's role is fixed: `U (organization_id) WHERE role
                      = 'OWNER'` permits exactly one, and ownership transfer is
                      not a V1 capability. */}
                  {isAdmin && !isOwner ? (
                    <Select
                      value={membership.role}
                      onChange={(event) =>
                        changeRole.mutate({
                          id: membership.id,
                          role: event.target.value as "ADMIN" | "MEMBER",
                        })
                      }
                    >
                      <option value="ADMIN">Admin</option>
                      <option value="MEMBER">Member</option>
                    </Select>
                  ) : (
                    <span className="text-sm text-muted-foreground">
                      {membership.role.toLowerCase()}
                    </span>
                  )}

                  {isAdmin && !isOwner && !isSelf && (
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => removeMember.mutate(membership.id)}
                    >
                      Remove
                    </Button>
                  )}
                </div>
              </li>
            );
          })}
        </ul>
      </Card>

      {isAdmin && (
        <Card>
          <CardTitle>Invite a colleague</CardTitle>
          <CardDescription className="mt-2">
            They will receive a single-use link that expires in seven days. It only works for
            the address you enter here, on an account whose email is verified.
          </CardDescription>

          <form onSubmit={onInvite} className="mt-4 flex flex-wrap items-end gap-3">
            <div className="grid min-w-64 flex-1 gap-2">
              <Label htmlFor="email">Email address</Label>
              <Input
                id="email"
                type="email"
                value={email}
                onChange={(event) => setEmail(event.target.value)}
                placeholder="colleague@yourcompany.com"
                required
              />
            </div>
            <div className="grid gap-2">
              <Label htmlFor="role">Role</Label>
              <Select
                id="role"
                value={role}
                onChange={(event) => setRole(event.target.value as "ADMIN" | "MEMBER")}
              >
                <option value="MEMBER">Member</option>
                <option value="ADMIN">Admin</option>
              </Select>
            </div>
            <Button type="submit" disabled={inviteMember.isPending}>
              {inviteMember.isPending ? "Sending…" : "Send invitation"}
            </Button>
          </form>

          {inviteMember.isError && (
            <p className="mt-3 text-sm text-destructive">
              {errorMessage(inviteMember.error)}
            </p>
          )}
        </Card>
      )}

      {invitations !== undefined && invitations.data.length > 0 && (
        <Card>
          <CardTitle>Pending invitations</CardTitle>
          <ul className="mt-4 divide-y divide-border">
            {invitations.data.map((invitation) => (
              <li
                key={invitation.id}
                className="flex items-center justify-between gap-4 py-3"
              >
                <div>
                  <p className="text-sm font-medium">{invitation.email}</p>
                  <p className="text-sm text-muted-foreground">
                    {invitation.role.toLowerCase()} · expires{" "}
                    {new Date(invitation.expires_at).toLocaleDateString()}
                  </p>
                </div>
                {isAdmin && (
                  <Button
                    variant="ghost"
                    size="sm"
                    onClick={() => revokeInvitation.mutate(invitation.id)}
                  >
                    Revoke
                  </Button>
                )}
              </li>
            ))}
          </ul>
        </Card>
      )}
    </div>
  );
}
