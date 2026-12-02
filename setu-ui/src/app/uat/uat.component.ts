import { Component, OnInit } from '@angular/core';
import { CommonModule } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { ApiService } from '../api.service';

@Component({
  selector: 'app-uat',
  standalone: true,
  imports: [CommonModule, FormsModule],
  template: `
    <div class="uat-wrap">
      <div class="head-row">
        <h3>UAT — Driver Conversation, Triage &amp; Main UI Reflection</h3>
        <button class="btn btn-danger" (click)="wipe()">Wipe UAT State</button>
      </div>

      <div class="uat-grid" *ngIf="activity">
        <!-- Driver Conversation with Driver Tabs -->
        <section class="card">
          <div class="tab-pills">
            <button class="pill" *ngFor="let d of drivers" [class.active]="driverId === d"
                    (click)="driverId = d">{{ d }}</button>
          </div>
          <div class="chat-box">
            <div class="msg" *ngFor="let m of (activity.driver_chats?.[driverId] || [])" [class.driver]="m.who==='driver'">
              <span class="meta">{{ m.meta }} · {{ m.time }}</span>
              <div>{{ m.text }}</div>
            </div>
            <p class="muted" *ngIf="!(activity.driver_chats?.[driverId] || []).length">No messages yet for {{ driverId }}.</p>
          </div>
          <div class="form-row">
            <input class="msg-in" [(ngModel)]="text" placeholder="Type driver message (e.g. ETA 11:00)" (keydown.enter)="$event.preventDefault(); sendSim()" />
            <button class="btn btn-primary" [disabled]="sending" (click)="sendSim()">{{ sending ? 'Sending...' : 'Send' }}</button>
          </div>
          <div class="triage-box" *ngIf="result">
            <strong>Triage Agent Response:</strong>
            <span class="badge badge-blue">{{ result.status }}</span>
            <p class="muted">{{ result.reply || result.question }}</p>
          </div>
          <div class="triage-box" *ngIf="activeDriverShipment() as sh">
            <strong>Bay Status ({{ sh.shipment_id }} · {{ sh.dock_code || 'Unassigned' }}):</strong>
            <span class="badge badge-blue">{{ sh.lifecycle_stage || sh.current_status }}</span>
            <div class="form-row" *ngIf="sh.appointment_id" style="margin-top:6px">
              <button class="btn btn-primary btn-xs" *ngIf="sh.lifecycle_stage==='CHECKED_IN'" (click)="startLoading(sh.appointment_id)">Start Filling</button>
              <button class="btn btn-success btn-xs" *ngIf="sh.lifecycle_stage==='LOADING'" (click)="releaseBay(sh.appointment_id)">Finish &amp; Release</button>
              <button class="btn btn-warning btn-xs" *ngIf="sh.lifecycle_stage==='READY_CHECKOUT'" (click)="checkout(sh.appointment_id)">Checkout</button>
              <button class="btn btn-danger btn-xs" *ngIf="sh.lifecycle_stage==='ASSIGNED'" (click)="noShow(sh.appointment_id)">No-Show</button>
            </div>
          </div>
        </section>

        <!-- Manager Escalations & Main UI Bay Reflection -->
        <section class="card">
          <h3>Manager Escalation Window</h3>
          <p class="muted" *ngIf="!(activity.escalations || []).length">No pending escalations.</p>
          <div class="esc-item" *ngFor="let e of (activity.escalations || [])">
            <div class="head-row">
              <strong>{{ e.shipment_id || e.candidates?.[0] || e.case_id }} ({{ e.driver_id || 'Driver' }})</strong>
              <span class="badge badge-red">{{ e.reason || 'ESCALATED' }}</span>
            </div>
            <div class="form-row" style="margin-top:8px">
              <button class="btn btn-primary btn-xs" *ngFor="let opt of (e.override_options || [])"
                      (click)="resolveEsc(e.case_id, opt.slot_id)">
                Accept {{ opt.dock }} &#64; {{ opt.start }}
              </button>
              <button class="btn btn-warning btn-xs" (click)="ackEsc(e.case_id)">Acknowledge &amp; Hold</button>
              <button class="btn btn-secondary btn-xs" (click)="rejectEsc(e.case_id)">Reject</button>
            </div>
          </div>
        </section>
      </div>
    </div>
  `,
  styles: [`
    .uat-wrap { display: flex; flex-direction: column; gap: 16px; }
    .uat-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
    .head-row { display: flex; justify-content: space-between; align-items: center; }
    .tab-pills { display: flex; gap: 6px; margin-bottom: 10px; }
    .pill { border: 1px solid var(--border); background: var(--bg-subtle); padding: 5px 12px; border-radius: 999px; cursor: pointer; font-size: 12px; }
    .pill.active { background: var(--accent); color: #fff; border-color: var(--accent); }
    .muted { color: var(--text-muted); margin: 4px 0 0; font-size: 12px; }
    .form-row { display: flex; gap: 8px; align-items: center; }
    .msg-in { flex: 1; }
    .chat-box { display: flex; flex-direction: column; gap: 6px; max-height: 280px; overflow-y: auto; margin-bottom: 10px; }
    .msg { padding: 8px 10px; border-radius: 8px; background: var(--bg-subtle); font-size: 12px; }
    .msg.driver { background: #EFF6FF; }
    .meta { font-size: 10px; color: var(--text-muted); display: block; }
    .triage-box { margin-top: 10px; padding: 10px; border-radius: 8px; background: var(--bg-subtle); font-size: 12px; display: flex; flex-direction: column; gap: 4px; }
    .esc-item { border: 1px solid var(--border); border-radius: 8px; padding: 8px; margin: 8px 0; background: var(--bg-subtle); }
    .bay-mini { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; padding: 6px 0; border-top: 1px solid var(--border); font-size: 12px; }
    .btn-xs { padding: 4px 8px; font-size: 11px; }
  `]
})
export class UatComponent implements OnInit {
  drivers = ['DRV001', 'DRV002', 'DRV003', 'DRV006'];
  driverId = 'DRV001';
  text = '';
  sending = false;
  result: any = null;
  activity: any = null;

  constructor(private api: ApiService) {}

  ngOnInit(): void { this.refresh(); }

  private liveNow(): string {
    return new Date().toTimeString().slice(0, 5);
  }

  refresh(): void {
    this.api.activity(this.liveNow(), this.api.facilityId).subscribe((res) => (this.activity = res));
  }

  activeDriverShipment(): any {
    return (this.activity?.shipments || []).find((s: any) => s.driver_id === this.driverId);
  }

  fmtMin(m: number): string {
    return `${Math.floor(m / 60).toString().padStart(2, '0')}:${(m % 60).toString().padStart(2, '0')}`;
  }

  sendSim(): void {
    const msg = this.text.trim();
    if (this.sending || !msg) return;
    this.sending = true;
    this.text = '';
    this.api.postMessage({
      external_id: `uat-${Date.now()}`, sender: this.driverId,
      thread_id: `${this.driverId}-uat`, now: this.liveNow(), text: msg,
    }).subscribe({
      next: (res) => { this.result = res; this.refresh(); },
      error: () => { this.sending = false; },
      complete: () => { this.sending = false; },
    });
  }

  startLoading(aptId: string): void {
    this.api.startLoading(aptId, this.liveNow()).subscribe(() => this.refresh());
  }

  releaseBay(aptId: string): void {
    this.api.releaseBay(aptId, this.liveNow()).subscribe(() => this.refresh());
  }

  checkout(aptId: string): void {
    this.api.checkout(aptId, true, this.liveNow()).subscribe(() => this.refresh());
  }

  noShow(aptId: string): void {
    this.api.noShow(aptId, this.liveNow()).subscribe(() => this.refresh());
  }

  resolveEsc(caseId: string, slotId: string): void {
    this.api.resolveEscalation(caseId, { action: 'APPROVE', slot_id: slotId, now: this.liveNow() }).subscribe(() => this.refresh());
  }

  ackEsc(caseId: string): void {
    this.api.resolveEscalation(caseId, { action: 'ADVISE', now: this.liveNow() }).subscribe(() => this.refresh());
  }

  rejectEsc(caseId: string): void {
    this.api.resolveEscalation(caseId, { action: 'REJECT', now: this.liveNow() }).subscribe(() => this.refresh());
  }

  wipe(): void {
    this.api.wipeUat(this.liveNow()).subscribe(() => { this.result = null; this.refresh(); });
  }
}
