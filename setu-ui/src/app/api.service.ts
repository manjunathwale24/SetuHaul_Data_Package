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

  driverLogin(driver_id: string): Observable<any> {
    return this.http.post('/driver/login', { driver_id });
  }

  managerLogin(facility_id: string, actor = 'Shift Manager'): Observable<any> {
    return this.http.post('/manager/login', { facility_id, actor });
  }

  driverMe(): Observable<any> {
    return this.http.get('/driver/me', { headers: this.headers() });
  }

  activity(now = '10:30', facility_id = this.facilityId): Observable<any> {
    return this.http.get(`/activity?now=${encodeURIComponent(now)}&facility_id=${encodeURIComponent(facility_id)}`, { headers: this.headers() });
  }

  facilities(): Observable<any> {
    return this.http.get('/facilities', { headers: this.headers() });
  }

  calendar(months = 3, facility_id = this.facilityId): Observable<any> {
    return this.http.get(`/calendar?months=${months}&facility_id=${encodeURIComponent(facility_id)}`, { headers: this.headers() });
  }

  onboardFacility(payload: any): Observable<any> {
    return this.http.post('/facilities/onboard', payload, { headers: this.headers() });
  }

  postMessage(payload: any): Observable<any> {
    return this.http.post('/messages', payload, { headers: this.headers() });
  }

  resolveEscalation(caseId: string, payload: any): Observable<any> {
    return this.http.post(`/escalations/${encodeURIComponent(caseId)}/resolve`, payload, { headers: this.headers() });
  }

  updateDockState(dockCode: string, payload: any): Observable<any> {
    return this.http.post(`/docks/${encodeURIComponent(dockCode)}/state`, payload, { headers: this.headers() });
  }

  checkin(aptId: string, code: string, now = '10:30'): Observable<any> {
    return this.http.post(`/appointments/${encodeURIComponent(aptId)}/checkin`, { code, now }, { headers: this.headers() });
  }

  startLoading(aptId: string, now = '10:30'): Observable<any> {
    return this.http.post(`/appointments/${encodeURIComponent(aptId)}/start-loading`, { now }, { headers: this.headers() });
  }

  releaseBay(aptId: string, now = '10:30'): Observable<any> {
    return this.http.post(`/appointments/${encodeURIComponent(aptId)}/release-bay`, { now }, { headers: this.headers() });
  }

  checkout(aptId: string, force = false, now = '10:30'): Observable<any> {
    return this.http.post(`/appointments/${encodeURIComponent(aptId)}/checkout`, { force, now }, { headers: this.headers() });
  }

  noShow(aptId: string, now = '10:30'): Observable<any> {
    return this.http.post(`/appointments/${encodeURIComponent(aptId)}/no-show`, { now }, { headers: this.headers() });
  }

  closeThread(threadKey: string, now = '10:30'): Observable<any> {
    return this.http.post(`/threads/${encodeURIComponent(threadKey)}/close`, { now }, { headers: this.headers() });
  }

  reopenThread(threadKey: string, now = '10:30'): Observable<any> {
    return this.http.post(`/threads/${encodeURIComponent(threadKey)}/reopen`, { now }, { headers: this.headers() });
  }

  wipeUat(now = '12:00'): Observable<any> {
    return this.http.post('/uat/wipe', { now }, { headers: this.headers() });
  }
}
