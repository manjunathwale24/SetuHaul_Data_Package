import { Injectable } from '@angular/core';
import { HttpClient, HttpHeaders } from '@angular/common/http';
import { Observable } from 'rxjs';

@Injectable({ providedIn: 'root' })
export class ApiService {
  constructor(private http: HttpClient) {}

  get token(): string | null {
    return localStorage.getItem('setu_token');
  }

  get role(): 'DRIVER' | 'MANAGER' | null {
    return (localStorage.getItem('setu_role') as 'DRIVER' | 'MANAGER' | null);
  }

  get actor(): string {
    return localStorage.getItem('setu_actor') || '';
  }

  get driverId(): string {
    return localStorage.getItem('setu_driver_id') || '';
  }

  get facilityId(): string {
    return localStorage.getItem('setu_facility') || 'FAC-JAI-01';
  }

  setFacility(fid: string): void {
    localStorage.setItem('setu_facility', fid);
  }

  saveSession(data: { token: string; role: 'DRIVER' | 'MANAGER'; actor?: string; name?: string; driver_id?: string; facility_id?: string }): void {
    localStorage.setItem('setu_token', data.token);
    localStorage.setItem('setu_role', data.role);
    localStorage.setItem('setu_actor', data.actor || data.name || '');
    if (data.driver_id) localStorage.setItem('setu_driver_id', data.driver_id);
    if (data.facility_id) localStorage.setItem('setu_facility', data.facility_id);
  }

  logout(): void {
    localStorage.removeItem('setu_token');
    localStorage.removeItem('setu_role');
    localStorage.removeItem('setu_actor');
    localStorage.removeItem('setu_driver_id');
  }

  private headers(): HttpHeaders {
    const t = this.token;
    return t ? new HttpHeaders({ Authorization: `Bearer ${t}` }) : new HttpHeaders();
  }

  private url(path: string): string {
    return `/api${path}`;
  }

  driverLogin(driver_id: string): Observable<any> {
    return this.http.post(this.url('/driver/login'), { driver_id });
  }

  managerLogin(facility_id: string, actor = 'Shift Manager'): Observable<any> {
    return this.http.post(this.url('/manager/login'), { facility_id, actor });
  }

  driverMe(): Observable<any> {
    return this.http.get(this.url('/driver/me'), { headers: this.headers() });
  }

  activity(now = '10:30', facility_id = this.facilityId): Observable<any> {
    return this.http.get(this.url(`/activity?now=${encodeURIComponent(now)}&facility_id=${encodeURIComponent(facility_id)}`), { headers: this.headers() });
  }

  facilities(): Observable<any> {
    return this.http.get(this.url('/facilities'), { headers: this.headers() });
  }

  calendar(months = 3, facility_id = this.facilityId): Observable<any> {
    return this.http.get(this.url(`/calendar?months=${months}&facility_id=${encodeURIComponent(facility_id)}`), { headers: this.headers() });
  }

  onboardFacility(payload: any): Observable<any> {
    return this.http.post(this.url('/facilities/onboard'), payload, { headers: this.headers() });
  }

  postMessage(payload: any): Observable<any> {
    return this.http.post(this.url('/messages'), payload, { headers: this.headers() });
  }

  resolveEscalation(caseId: string, payload: any): Observable<any> {
    return this.http.post(this.url(`/escalations/${encodeURIComponent(caseId)}/resolve`), payload, { headers: this.headers() });
  }

  confirmHold(groupKey: string, now = '10:30'): Observable<any> {
    return this.http.post(this.url(`/holds/${encodeURIComponent(groupKey)}/confirm`), { now, warehouse_ref: `WH-${Date.now()}` }, { headers: this.headers() });
  }

  releaseHold(groupKey: string, now = '10:30'): Observable<any> {
    return this.http.post(this.url(`/holds/${encodeURIComponent(groupKey)}/release`), { now, actor: 'Shift Manager' }, { headers: this.headers() });
  }

  updateDockState(dockCode: string, payload: any): Observable<any> {
    return this.http.post(this.url(`/docks/${encodeURIComponent(dockCode)}/state`), payload, { headers: this.headers() });
  }

  checkin(aptId: string, code: string, now = '10:30'): Observable<any> {
    return this.http.post(this.url(`/appointments/${encodeURIComponent(aptId)}/checkin`), { code, now }, { headers: this.headers() });
  }

  startLoading(aptId: string, now = '10:30'): Observable<any> {
    return this.http.post(this.url(`/appointments/${encodeURIComponent(aptId)}/start-loading`), { now }, { headers: this.headers() });
  }

  releaseBay(aptId: string, now = '10:30'): Observable<any> {
    return this.http.post(this.url(`/appointments/${encodeURIComponent(aptId)}/release-bay`), { now }, { headers: this.headers() });
  }

  checkout(aptId: string, force = false, now = '10:30'): Observable<any> {
    return this.http.post(this.url(`/appointments/${encodeURIComponent(aptId)}/checkout`), { force, now }, { headers: this.headers() });
  }

  noShow(aptId: string, now = '10:30'): Observable<any> {
    return this.http.post(this.url(`/appointments/${encodeURIComponent(aptId)}/no-show`), { now }, { headers: this.headers() });
  }

  closeThread(threadKey: string, now = '10:30'): Observable<any> {
    return this.http.post(this.url(`/threads/${encodeURIComponent(threadKey)}/close`), { now }, { headers: this.headers() });
  }

  reopenThread(threadKey: string, now = '10:30'): Observable<any> {
    return this.http.post(this.url(`/threads/${encodeURIComponent(threadKey)}/reopen`), { now }, { headers: this.headers() });
  }

  wipeUat(now = '12:00'): Observable<any> {
    return this.http.post(this.url('/uat/wipe'), { now }, { headers: this.headers() });
  }
}
