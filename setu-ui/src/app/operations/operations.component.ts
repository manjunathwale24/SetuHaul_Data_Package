import { Component, OnInit, OnDestroy } from '@angular/core';
import { CommonModule } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { ApiService } from '../api.service';

@Component({
  selector: 'app-operations',
  standalone: true,
  imports: [CommonModule, FormsModule],
  template: `
    <div class="ops-wrap" *ngIf="data; else loading">
      <div class="kpi-row">
        <div class="card kpi"><span class="kpi-label">Inbound</span><strong class="kpi-val">{{ data.counts?.inbound || 0 }}</strong></div>
        <div class="card kpi"><span class="kpi-label">At Gate</span><strong class="kpi-val">{{ data.counts?.at_gate || 0 }}</strong></div>
        <div class="card kpi"><span class="kpi-label">Booked / Pending</span><strong class="kpi-val">{{ data.counts?.booked || 0 }} / {{ data.counts?.pending || 0 }}</strong></div>
        <div class="card kpi"><span class="kpi-label">Alerts</span><strong class="kpi-val err">{{ data.counts?.alerts || 0 }}</strong></div>
      </div>

      <div class="grid-2">
        <!-- Shift Manager Escalations -->
        <section class="card">
          <div class="sec-head">
            <h3>Shift Manager Escalations</h3>
            <span class="badge badge-amber">{{ (data.escalations || []).length }} Pending</span>
          </div>
          <p class="muted" *ngIf="!(data.escalations || []).length">All normal arrivals are auto-assigned by AI. Zero escalations pending.</p>
          <div class="esc-item" *ngFor="let e of data.escalations; trackBy: trackCase">
            <div class="esc-top">
              <strong>{{ e.shipment_id || e.candidates?.[0] || e.case_id }} ({{ e.driver_id || 'Driver' }})</strong>
              <span class="badge badge-red">{{ e.reason || 'ESCALATED' }}</span>
            </div>
            <p class="muted">{{ e.summary || e.message }}</p>
            <div class="esc-actions">
              <button class="btn btn-primary" *ngFor="let opt of (e.override_options || [])"
                      (click)="resolveEsc(e.case_id, opt.slot_id)">
                Assign {{ opt.dock }} &#64; {{ opt.start }}
              </button>
              <button class="btn btn-warning" (click)="ackEsc(e.case_id)">Acknowledge &amp; Hold</button>
              <button class="btn btn-secondary" (click)="rejectEsc(e.case_id)">Reject</button>
            </div>
          </div>
        </section>

        <!-- Unified Driver Communication Window -->
        <section class="card">
          <div class="sec-head">
            <h3>Driver Communication Window</h3>
            <div class="tab-pills">
              <button class="pill" [class.active]="threadFilter==='active'" (click)="threadFilter='active'">Active</button>
              <button class="pill" [class.active]="threadFilter==='closed'" (click)="threadFilter='closed'">Closed</button>
            </div>
          </div>
          <div class="thread-list">
            <div class="thread-card" *ngFor="let d of visibleDrivers()">
              <div class="thread-head">
                <strong>{{ d }}</strong>
                <button class="btn btn-secondary btn-xs" *ngIf="!isClosed(d)" (click)="closeThread(d)">Close</button>
                <button class="btn btn-secondary btn-xs" *ngIf="isClosed(d)" (click)="reopenThread(d)">Reopen</button>
              </div>
              <div class="chat-msgs">
                <div class="msg" *ngFor="let m of (data.driver_chats?.[d] || []).slice(-4)" [class.driver]="m.who==='driver'">
                  <span class="msg-meta">{{ m.meta }} · {{ m.time }}</span>
                  <div>{{ m.text }}</div>
                </div>
              </div>
            </div>
          </div>
        </section>
      </div>

      <!-- Dock Bays -->
      <section class="card">
        <div class="sec-head">
          <h3>Dock Bays ({{ data.facility }})</h3>
          <span class="badge badge-green">LIVE · {{ todayDate }} {{ liveClock }}</span>
        </div>
        <div class="bay-grid">
          <div class="bay-card" *ngFor="let dock of (data.docks || []); trackBy: trackDock">
            <div class="bay-top">
              <strong>{{ dock.dock }}</strong>
              <span class="badge badge-blue">{{ dock.type }}</span>
            </div>
            <div class="slot-row" *ngFor="let s of dock.slots">
              <span class="slot-time">{{ fmtMin(s.start) }}</span>
              <span class="badge" [ngClass]="stateBadge(s.state)">{{ s.state }}</span>
              <span class="muted" *ngIf="s.shipment_id">{{ s.shipment_id }}</span>
            </div>
          </div>
        </div>
      </section>

      <!-- Active Shipments Lifecycle -->
      <section class="card" *ngIf="(data.shipments || []).length">
        <div class="sec-head">
          <h3>Active Yard &amp; Dock Shipments</h3>
        </div>
        <table class="tbl">
          <thead>
            <tr>
              <th>Shipment</th><th>Driver</th><th>Bay</th><th>Stage</th><th>Actions</th>
            </tr>
          </thead>
          <tbody>
            <tr *ngFor="let sh of data.shipments; trackBy: trackShp">
              <td><strong>{{ sh.shipment_id }}</strong></td>
              <td>{{ sh.driver_id }}</td>
              <td>{{ sh.dock_code || '—' }} {{ sh.slot_start || '' }}<span *ngIf="sh.slot_end">–{{ sh.slot_end }}</span></td>
              <td>
                <span class="badge badge-blue">{{ sh.lifecycle_stage || sh.current_status }}</span>
                <span class="badge badge-red" *ngIf="isDelayed(sh)" style="margin-left:6px">DELAYED</span>
              </td>
              <td class="act-cell">
                <button class="btn btn-success btn-xs" *ngIf="sh.hold_group" (click)="confirmHold(sh.hold_group)">Confirm</button>
                <button class="btn btn-secondary btn-xs" *ngIf="sh.hold_group" (click)="releaseHold(sh.hold_group)">Release</button>
                <button class="btn btn-primary btn-xs" *ngIf="sh.appointment_id && sh.lifecycle_stage==='CHECKED_IN'"
                        (click)="startLoading(sh.appointment_id)">Start Filling</button>
                <button class="btn btn-success btn-xs" *ngIf="sh.appointment_id && sh.lifecycle_stage==='LOADING'"
                        (click)="releaseBay(sh.appointment_id)">Finish &amp; Release</button>
                <button class="btn btn-warning btn-xs" *ngIf="sh.appointment_id && sh.lifecycle_stage==='READY_CHECKOUT'"
                        (click)="forceCheckout(sh.appointment_id)">Force Checkout</button>
                <button class="btn btn-danger btn-xs" *ngIf="sh.appointment_id && sh.lifecycle_stage==='ASSIGNED'"
                        (click)="noShow(sh.appointment_id)">No-Show</button>
              </td>
            </tr>
          </tbody>
        </table>
      </section>
      <!-- 3-Month Shipment & Dock Calendar (1 Month Paginated) -->
      <section class="card" *ngIf="calDays.length">
        <div class="sec-head">
          <h3>Shipment &amp; Dock Calendar — {{ monthLabel() }}</h3>
          <div class="tab-pills">
            <input type="date" [value]="selectedDay?.date || todayDate" [min]="calDays[0]?.date" [max]="calDays[calDays.length-1]?.date"
                   (change)="pickDate($any($event.target).value)" />
            <button class="pill" [disabled]="calMonthIdx === 0" (click)="calMonthIdx = calMonthIdx - 1">Prev</button>
            <button class="pill" [disabled]="calMonthIdx >= 2" (click)="calMonthIdx = calMonthIdx + 1">Next</button>
          </div>
        </div>
        <div class="cal-weekdays">
          <span *ngFor="let w of ['Sun','Mon','Tue','Wed','Thu','Fri','Sat']">{{ w }}</span>
        </div>
        <div class="cal-grid">
          <div class="cal-pad" *ngFor="let p of monthPads()"></div>
          <button class="cal-day" *ngFor="let d of monthDays()" (click)="selectedDay = d"
                  [class.today]="d.date === todayDate"
                  [class.active]="selectedDay?.date === d.date">
            <span class="cal-dt">{{ d.date.slice(8) }}</span>
            <span class="cal-cnt">{{ d.shipments }} shipments</span>
            <span class="cal-cnt">{{ d.booked_slots }}/{{ d.total_slots }} slots</span>
          </button>
        </div>
      </section>
    </div>
    <ng-template #loading><div class="card">Loading yard operations...</div></ng-template>
  `,
  styles: [`
    .ops-wrap { display: flex; flex-direction: column; gap: 16px; }
    .kpi-row { display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; }
    .kpi { display: flex; flex-direction: column; gap: 4px; }
    .kpi-label { font-size: 12px; color: var(--text-muted); font-weight: 500; }
    .kpi-val { font-size: 24px; font-family: 'Space Grotesk', sans-serif; }
    .kpi-val.err { color: var(--error); }
    .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
    .sec-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; }
    .muted { color: var(--text-muted); font-size: 12px; margin: 0; }
    .esc-item { border: 1px solid var(--border); border-radius: 8px; padding: 10px; margin-bottom: 8px; background: var(--bg-subtle); }
    .esc-top { display: flex; justify-content: space-between; margin-bottom: 4px; }
    .esc-actions { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 8px; }
    .tab-pills { display: flex; gap: 6px; }
    .pill { border: 1px solid var(--border); background: var(--bg-subtle); padding: 4px 10px; border-radius: 999px; cursor: pointer; font-size: 12px; }
    .pill.active { background: var(--accent); color: #fff; border-color: var(--accent); }
    .thread-list { display: flex; flex-direction: column; gap: 10px; max-height: 320px; overflow-y: auto; }
    .thread-card { border: 1px solid var(--border); border-radius: 8px; padding: 10px; }
    .thread-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px; }
    .chat-msgs { display: flex; flex-direction: column; gap: 4px; }
    .msg { font-size: 12px; padding: 6px 8px; border-radius: 6px; background: var(--bg-subtle); }
    .msg.driver { background: #EFF6FF; }
    .msg-meta { font-size: 10px; color: var(--text-muted); display: block; }
    .bay-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; }
    .bay-card { border: 1px solid var(--border); border-radius: 8px; padding: 10px; }
    .bay-top { display: flex; justify-content: space-between; margin-bottom: 8px; }
    .slot-row { display: flex; align-items: center; gap: 8px; font-size: 12px; padding: 3px 0; border-top: 1px solid var(--bg-subtle); }
    .slot-time { width: 42px; font-weight: 500; }
    .tbl { width: 100%; border-collapse: collapse; font-size: 13px; }
    .tbl th, .tbl td { text-align: left; padding: 8px; border-bottom: 1px solid var(--border); }
    .act-cell { display: flex; gap: 6px; }
    .btn-xs { padding: 4px 8px; font-size: 11px; }
    .cal-weekdays { display: grid; grid-template-columns: repeat(7, 1fr); gap: 8px; margin-bottom: 6px; text-align: center; font-size: 11px; font-weight: 600; color: var(--text-muted); }
    .cal-grid { display: grid; grid-template-columns: repeat(7, 1fr); gap: 8px; }
    .cal-pad { min-height: 76px; }
    .cal-day { min-height: 76px; border: 1px solid var(--border); border-radius: 10px; padding: 8px; background: var(--bg-surface); box-shadow: var(--neu-out-sm); cursor: pointer; text-align: left; display: flex; flex-direction: column; justify-content: space-between; }
    .cal-day.active { border-color: var(--accent); background: #EFF6FF; }
    .cal-day.today { border: 2px solid var(--success); background: #ECFDF5; }
    .cal-dt { font-weight: 700; font-size: 14px; font-family: 'Space Grotesk', sans-serif; }
    .cal-cnt { font-size: 11px; color: var(--text-muted); }
  `]
})
export class OperationsComponent implements OnInit, OnDestroy {
  data: any = null;
  calDays: any[] = [];
  calMonthIdx = 0;
  todayDate = new Date().toISOString().slice(0, 10);
  liveClock = new Date().toTimeString().slice(0, 8);
  selectedDay: any = null;
  threadFilter: 'active' | 'closed' = 'active';
  private timer: any;
  private clockTimer: any;
  private onVisibilityChange = (): void => {
    if (typeof document !== 'undefined' && !document.hidden) {
      this.refresh();
    }
  };

  constructor(private api: ApiService) {}

  ngOnInit(): void {
    this.ensureManagerSession();
    this.refresh();
    this.timer = setInterval(() => {
      if (typeof document === 'undefined' || !document.hidden) {
        this.refresh();
      }
    }, 4000);
    this.clockTimer = setInterval(() => (this.liveClock = new Date().toTimeString().slice(0, 8)), 1000);
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', this.onVisibilityChange);
    }
  }

  trackShp(_: number, s: any): string { return s.shipment_id; }
  trackDock(_: number, d: any): string { return d.dock; }
  trackCase(_: number, e: any): string { return e.case_id; }

  ngOnDestroy(): void {
    if (this.timer) clearInterval(this.timer);
    if (this.clockTimer) clearInterval(this.clockTimer);
    if (typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', this.onVisibilityChange);
    }
  }

  liveNow(): string {
    return new Date().toTimeString().slice(0, 5);
  }

  isDelayed(sh: any): boolean {
    if (!sh?.appointment_id) return false;
    const now = this.liveNow();
    if (sh.slot_end && now > sh.slot_end && ['ASSIGNED', 'CHECKED_IN', 'LOADING', 'READY_CHECKOUT'].includes(sh.lifecycle_stage)) return true;
    return sh.lifecycle_stage === 'ASSIGNED' && !!sh.slot_start && now > sh.slot_start;
  }

  private ensureManagerSession(): void {
    if (!this.api.token) {
      this.api.managerLogin(this.api.facilityId).subscribe((res) => this.api.saveSession(res));
    }
  }

  refresh(): void {
    this.api.activity(this.liveNow(), this.api.facilityId).subscribe((res) => (this.data = res));
    this.api.calendar(3, this.api.facilityId).subscribe((res) => {
      this.calDays = res.days || [];
      if (!this.selectedDay && this.calDays.length) this.selectedDay = this.calDays.find((d: any) => d.date === this.todayDate) || this.calDays[0];
    });
  }

  fmtMin(m: number): string {
    const h = Math.floor(m / 60).toString().padStart(2, '0');
    const mm = (m % 60).toString().padStart(2, '0');
    return `${h}:${mm}`;
  }

  stateBadge(st: string): string {
    if (st === 'FREE' || st === 'OPEN') return 'badge-green';
    if (st === 'BLOCKED') return 'badge-red';
    if (st === 'BOOKED' || st === 'WIP') return 'badge-blue';
    if (st === 'REQUESTED' || st === 'HELD') return 'badge-amber';
    return 'badge-gray';
  }

  isClosed(driverId: string): boolean {
    const t = (this.data?.threads || []).find((x: any) => x.driver_id === driverId);
    return !!t?.closed;
  }

  visibleDrivers(): string[] {
    const all = Object.keys(this.data?.driver_chats || {});
    return all.filter((d) => (this.threadFilter === 'closed' ? this.isClosed(d) : !this.isClosed(d)));
  }

  resolveEsc(caseId: string, slotId: string): void {
    this.api.resolveEscalation(caseId, { action: 'APPROVE', slot_id: slotId, now: '10:30' }).subscribe(() => this.refresh());
  }

  confirmHold(groupKey: string): void {
    this.api.confirmHold(groupKey, this.liveNow()).subscribe(() => this.refresh());
  }

  releaseHold(groupKey: string): void {
    this.api.releaseHold(groupKey, this.liveNow()).subscribe(() => this.refresh());
  }

  ackEsc(caseId: string): void {
    this.api.resolveEscalation(caseId, { action: 'ADVISE', now: this.liveNow() }).subscribe(() => this.refresh());
  }

  rejectEsc(caseId: string): void {
    this.api.resolveEscalation(caseId, { action: 'REJECT', now: '10:30' }).subscribe(() => this.refresh());
  }

  startLoading(aptId: string): void {
    this.api.startLoading(aptId, '10:30').subscribe(() => this.refresh());
  }

  releaseBay(aptId: string): void {
    this.api.releaseBay(aptId, '10:30').subscribe(() => this.refresh());
  }

  forceCheckout(aptId: string): void {
    this.api.checkout(aptId, true, '10:30').subscribe(() => this.refresh());
  }

  noShow(aptId: string): void {
    this.api.noShow(aptId, '10:30').subscribe(() => this.refresh());
  }

  closeThread(driverId: string): void {
    const t = (this.data?.threads || []).find((x: any) => x.driver_id === driverId);
    const key = t?.thread_key || `DIRECT-${driverId}`;
    this.api.closeThread(key, '10:30').subscribe(() => this.refresh());
  }

  private monthPrefixes(): string[] {
    return Array.from(new Set(this.calDays.map((d) => d.date.slice(0, 7))));
  }

  monthLabel(): string {
    const p = this.monthPrefixes()[this.calMonthIdx];
    if (!p) return '';
    const dt = new Date(p + '-01T00:00:00');
    return dt.toLocaleString('en-US', { month: 'long', year: 'numeric' });
  }

  monthDays(): any[] {
    const prefix = this.monthPrefixes()[this.calMonthIdx];
    return prefix ? this.calDays.filter((d) => d.date.startsWith(prefix)) : [];
  }

  monthPads(): number[] {
    const first = this.monthDays()[0];
    if (!first) return [];
    const dow = new Date(first.date + 'T00:00:00').getDay();
    return Array.from({ length: dow }, (_, i) => i);
  }

  pickDate(val: string): void {
    const idx = this.monthPrefixes().indexOf(val.slice(0, 7));
    if (idx >= 0) this.calMonthIdx = idx;
    const found = this.calDays.find((d) => d.date === val);
    if (found) this.selectedDay = found;
  }

  reopenThread(driverId: string): void {
    const t = (this.data?.threads || []).find((x: any) => x.driver_id === driverId);
    const key = t?.thread_key || `DIRECT-${driverId}`;
    this.api.reopenThread(key, '10:30').subscribe(() => this.refresh());
  }
}
