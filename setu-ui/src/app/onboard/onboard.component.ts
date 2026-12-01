import { Component, OnInit } from '@angular/core';
import { CommonModule } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { ApiService } from '../api.service';

@Component({
  selector: 'app-onboard',
  standalone: true,
  imports: [CommonModule, FormsModule],
  template: `
    <div class="onb-grid">
      <section class="card">
        <h3>Onboard New Warehouse</h3>
        <div class="form-col">
          <input [(ngModel)]="form.facility_id" placeholder="Facility ID (e.g. FAC-PUN-01)" />
          <input [(ngModel)]="form.facility_name" placeholder="Facility Name" />
          <div class="row2">
            <input [(ngModel)]="form.city" placeholder="City" />
            <input [(ngModel)]="form.state" placeholder="State" />
          </div>
          <div class="row2">
            <input [(ngModel)]="form.open_time" placeholder="Open (08:00)" />
            <input [(ngModel)]="form.close_time" placeholder="Close (20:00)" />
          </div>
          <input type="number" [(ngModel)]="dockCount" placeholder="Number of Docks" />
          <button class="btn btn-primary" (click)="submit()">Onboard Warehouse</button>
          <p class="msg" *ngIf="msg">{{ msg }}</p>
        </div>
      </section>

      <section class="card">
        <h3>Active Facilities</h3>
        <div class="fac-item" *ngFor="let f of facilities">
          <div>
            <strong>{{ f.facility_id }}</strong> — {{ f.facility_name }}
            <div class="muted">{{ f.city }}, {{ f.state }} · {{ f.docks }} docks · {{ f.open_slots }} open slots</div>
          </div>
          <button class="btn btn-secondary" (click)="switchFacility(f.facility_id)">Switch</button>
        </div>
      </section>
    </div>
  `,
  styles: [`
    .onb-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
    .form-col { display: flex; flex-direction: column; gap: 10px; margin-top: 12px; }
    .row2 { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
    .fac-item { display: flex; justify-content: space-between; align-items: center; padding: 10px 0; border-bottom: 1px solid var(--border); }
    .muted { color: var(--text-muted); font-size: 12px; }
    .msg { color: var(--success); font-size: 13px; margin: 0; }
  `]
})
export class OnboardComponent implements OnInit {
  facilities: any[] = [];
  dockCount = 2;
  msg = '';
  form = {
    facility_id: '',
    facility_name: '',
    city: 'Pune',
    state: 'Maharashtra',
    open_time: '08:00',
    close_time: '20:00',
  };

  constructor(private api: ApiService) {}

  ngOnInit(): void {
    this.load();
  }

  load(): void {
    this.api.facilities().subscribe((res) => (this.facilities = res.facilities || []));
  }

  submit(): void {
    const docks = Array.from({ length: Math.max(1, this.dockCount) }, (_, i) => ({
      dock_code: `D${i + 1}`,
      dock_type: 'STANDARD',
      max_vehicle_weight_kg: 18000,
    }));
    this.api.onboardFacility({
      ...this.form,
      docks,
      contacts: [{ name: 'Site Lead', role: 'MANAGER', phone: '+91-9000000000' }],
    }).subscribe((res) => {
      this.msg = `Onboarded ${res.facility_id} (${res.slots_created} slots)`;
      this.load();
    });
  }

  switchFacility(fid: string): void {
    this.api.setFacility(fid);
    this.api.managerLogin(fid).subscribe((res) => {
      this.api.saveSession(res);
      this.msg = `Switched active facility to ${fid}`;
    });
  }
}
