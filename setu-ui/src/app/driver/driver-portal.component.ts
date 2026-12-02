import { Component, OnInit } from '@angular/core';
import { CommonModule } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { ApiService } from '../api.service';

@Component({
  selector: 'app-driver-portal',
  standalone: true,
  imports: [CommonModule, FormsModule],
  template: `
    <div class="drv-shell">
      <header class="drv-head">
        <div class="brand">SetuHaul Driver</div>
        <button class="btn btn-secondary" *ngIf="me" (click)="logout()">Sign Out</button>
      </header>

      <div class="card login-card" *ngIf="!me">
        <h2>Driver Portal Sign In</h2>
        <p class="muted">Enter your Driver ID to view your assigned bay, check-in PIN, and dispatch chat.</p>
        <div class="row">
          <input [(ngModel)]="driverIdInput" placeholder="Driver ID (e.g. DRV001)" />
          <button class="btn btn-primary" (click)="login()">Sign In</button>
        </div>
        <p class="err" *ngIf="err">{{ err }}</p>
      </div>

      <div class="drv-grid" *ngIf="me">
        <section class="card">
          <h3>Active Trip — {{ me.name }} ({{ me.driver_id }})</h3>
          <div *ngIf="me.active_trip; else noTrip" class="trip-box">
            <div class="pin-banner">
              <div>
                <span class="muted">Assigned Bay</span>
                <div class="big">{{ me.active_trip.dock_code }} ({{ me.active_trip.slot_start }})</div>
              </div>
              <div>
                <span class="muted">Private Check-in PIN</span>
                <div class="big pin">{{ me.active_trip.checkin_code }}</div>
              </div>
            </div>
            <div class="stage-row">
              <span>Stage:</span>
              <span class="badge badge-blue">{{ me.active_trip.lifecycle_stage }}</span>
            </div>
            <div class="row" *ngIf="me.active_trip.lifecycle_stage === 'ASSIGNED'">
              <input [(ngModel)]="pinInput" placeholder="Enter 4-digit PIN" />
              <button class="btn btn-primary" (click)="checkIn()">Check In at Bay</button>
            </div>
            <button class="btn btn-success" *ngIf="me.active_trip.lifecycle_stage === 'READY_CHECKOUT'"
                    (click)="checkOut()">Check Out &amp; Leave</button>
          </div>
          <ng-template #noTrip><p class="muted">No active bay assignment yet. Send your ETA below.</p></ng-template>
        </section>

        <section class="card">
          <h3>Dispatch Assistant</h3>
          <div class="chat-box">
            <div class="msg" *ngFor="let c of (me.chats || [])" [class.driver]="c.who==='driver'">
              <span class="meta">{{ c.meta }} · {{ c.time }}</span>
              <div>{{ c.text }}</div>
            </div>
          </div>
          <div class="row">
            <input [(ngModel)]="chatInput" placeholder="Message dispatch (e.g. ETA 11:00)" />
            <button class="btn btn-primary" (click)="sendChat()">Send</button>
          </div>
        </section>
      </div>
    </div>
  `,
  styles: [`
    .drv-shell { max-width: 960px; margin: 0 auto; padding: 20px; display: flex; flex-direction: column; gap: 16px; }
    .drv-head { display: flex; justify-content: space-between; align-items: center; padding-bottom: 12px; border-bottom: 1px solid var(--border); }
    .brand { font-family: 'Space Grotesk', sans-serif; font-weight: 700; font-size: 20px; color: var(--text-primary); }
    .login-card { max-width: 440px; margin: 40px auto; display: flex; flex-direction: column; gap: 12px; }
    .drv-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
    .row { display: flex; gap: 8px; }
    .row input { flex: 1; }
    .pin-banner { display: flex; justify-content: space-between; background: var(--bg-subtle); padding: 14px; border-radius: 8px; margin: 12px 0; }
    .big { font-family: 'Space Grotesk', sans-serif; font-size: 22px; font-weight: 700; }
    .big.pin { color: var(--accent); letter-spacing: 0.1em; }
    .stage-row { display: flex; align-items: center; gap: 8px; margin-bottom: 12px; }
    .chat-box { display: flex; flex-direction: column; gap: 6px; max-height: 280px; overflow-y: auto; margin: 12px 0; }
    .msg { padding: 8px 10px; border-radius: 8px; background: var(--bg-subtle); font-size: 13px; }
    .msg.driver { background: #EFF6FF; }
    .meta { font-size: 10px; color: var(--text-muted); display: block; }
    .muted { color: var(--text-muted); font-size: 12px; margin: 0; }
    .err { color: var(--error); font-size: 12px; margin: 0; }
  `]
})
export class DriverPortalComponent implements OnInit {
  driverIdInput = 'DRV001';
  pinInput = '';
  chatInput = '';
  me: any = null;
  err = '';

  constructor(private api: ApiService) {}

  ngOnInit(): void {
    if (this.api.role === 'DRIVER' && this.api.token) {
      this.loadMe();
    }
  }

  login(): void {
    this.err = '';
    this.api.driverLogin(this.driverIdInput).subscribe({
      next: (res) => {
        this.api.saveSession(res);
        this.loadMe();
      },
      error: (e) => (this.err = e.error?.error || 'Login failed'),
    });
  }

  logout(): void {
    this.api.logout();
    this.me = null;
  }

  loadMe(): void {
    this.api.driverMe().subscribe({
      next: (res) => (this.me = res),
      error: () => this.logout(),
    });
  }

  private liveNow(): string {
    return new Date().toTimeString().slice(0, 5);
  }

  checkIn(): void {
    this.api.checkin(this.me.active_trip.appointment_id, this.pinInput, this.liveNow()).subscribe(() => this.loadMe());
  }

  checkOut(): void {
    this.api.checkout(this.me.active_trip.appointment_id, false, this.liveNow()).subscribe(() => this.loadMe());
  }

  sending = false;

  sendChat(): void {
    const msg = this.chatInput.trim();
    if (this.sending || !msg) return;
    this.sending = true;
    this.chatInput = '';
    this.api.postMessage({
      external_id: `drv-${Date.now()}`,
      sender: this.me.driver_id,
      thread_id: `DIRECT-${this.me.driver_id}`,
      now: this.liveNow(),
      text: msg,
      auto_confirm: true,
    }).subscribe({
      next: () => this.loadMe(),
      error: () => { this.sending = false; },
      complete: () => { this.sending = false; },
    });
  }
}
